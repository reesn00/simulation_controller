"""新树 CLI 入口——``python -m trajectory_pipeline.executor.cli run``。

子命令：

    run              跑一个 task（真实浏览器），落 P1
    gen              模块 1 采样：骨架 × persona → 任务实例计划（不联网）
    review           从 P1 存档导出**人工复核队列**（W1 正样本的唯一来源）
    check            只查能力（不跑任务）：执行层可达性 / Perceptor 能力边界
                     （``--driver camofox`` 探上游 REST 服务与实测指纹）
    check-persona    画像库覆盖度体检 + 判分保真探针体检（不联网）
    regenerate-rationales  存量 rationale 重生成（INC46 动作前动机口径，
                     需 TRAJECTORY_LLM_*；建议先 --dry-run）
    report           汇总 P1 存档的分支分布

为什么要有 ``check``：``run`` 失败时无法区分「网络不通」「浏览器起不来」
「感知层没有能力」——三者的处置完全不同。``check`` 在跑之前就把这三件事分开了，
避免把环境问题误读成「这批素材质量差」。

``gen`` 与 ``run`` 是**分开的两步**而不是一个命令的两步：生成不联网、跑要联网，
合成一条命令的后果是"跑不出数据"时分不清是 taskgen 挂了还是 obscura 起不来——
而这正是 W1 反复踩过的区分难题。``run --plan <file>`` 是把两步接起来的方式，
但仍然是两条命令——**换数据来源不该让执行端变形**。

``run`` 的两条路径
----------------
- ``run --task-id T001 --title 功夫``：手工路径。存档的 ``provenance``
  与 ``user_prompt`` 均为空，含义是「不是 taskgen 跑的」。
- ``run --plan gen_out.json``：计划路径。消费 :mod:`plan` 里那份
  **按文件格式读**的计划（不 import taskgen），检索式、**用户原话**与
  provenance 都来自计划，原样进存档供 persona 切片。控制流一行没变。

建议长批先 ``--dry-run``：真实浏览器每条约几十秒，跑之前值得先看一眼
"到底会跑哪些条目、跳过了哪些、为什么跳"。
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import inspect
import json
import logging
import os
import re
import shutil
import string
import sys
import traceback
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from types import MappingProxyType
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Final, Mapping, Sequence
from urllib.parse import urlsplit

from trajectory_pipeline.executor.actions import is_native_think
from trajectory_pipeline.executor.agent_loop import AgentBackend, AgentBudget
from trajectory_pipeline.executor.archive import (
    DEFAULT_ROOT,
    REVIEWED_SUFFIX,
    CredentialLeak,
    P1Archive,
    select_archives,
)
from trajectory_pipeline.executor import pool_add as pool_add_mod
from trajectory_pipeline.executor.browser.mcp_client import (
    EXE_ENV_VAR,
    McpClient,
    McpError,
)
from trajectory_pipeline.executor.branches import (
    COLLECTION_SIDE_BRANCHES,
    NON_SAMPLE_BRANCHES,
    RunLedger,
)
from trajectory_pipeline.executor import downgrade as downgrade_mod
from trajectory_pipeline.executor.degraded import FILTER_KEY_DEGRADED_OTHER
from trajectory_pipeline.executor import relabel as relabel_mod
from trajectory_pipeline.executor import pool_drop as pool_drop_mod
from trajectory_pipeline.executor import label_sync as label_sync_mod
from trajectory_pipeline.executor.browser.driver_factory import (
    DEFAULT_KIND,
    SUPPORTED_KINDS,
    make_driver,
)
from trajectory_pipeline.executor.browser.obscura_driver import FORBIDDEN_TOOLS
# 增量二十五：``DriverError`` 给 _collect_l4_text 鸭子协议降级用。
from trajectory_pipeline.executor.browser.page_driver import DriverError, DriverSessionError
from trajectory_pipeline.executor.dom import DEFAULT_MAX_CHARS, detect_block
from trajectory_pipeline.executor.integrity import (
    Severity, check_root, format_report,
)
from trajectory_pipeline.executor.mode import (
    AGENT,
    ENV_EXECUTOR_MODE,
    EXECUTOR_MODES,
    configured_mode,
)
from trajectory_pipeline.executor.orchestrator import (
    DISCOVERY_PATHS,
    Orchestrator,
    RunConfig,
    RunRecord,
)
from trajectory_pipeline.executor.plan import PlanError, load_plan
from trajectory_pipeline.executor.probe import (
    DEFAULT_TIMEOUT_S as MEDIA_DEFAULT_TIMEOUT_S,
    FFPROBE_BIN,
    PARTIAL_FREE_MAX_DURATION_S,
    PARTIAL_FREE_MAX_CURRENT_TIME_S,
    dump_media_result,
    dump_result,
    ffprobe_available,
    probe,
    probe_media,
    run_ffprobe_subprocess,
    to_branch,
    to_media_branch,
    probe_browser_media,
    to_browser_branch,
    dump_browser_result,
    BROWSER_DEFAULT_TIMEOUT_S,
    PROBE_WAIT_S,
)
# 2026-10-13 增量二十五：L4 VLM 复核串联。
# INC28_L1_WIRING_v1 配套：L1 ffprobe 真接入 BrowserProbeResult。
# 2026-10-13 增量三十四：MultimVLMReviewer + build_reviewer 工厂接入，
# CLI 加 --reviewer 选项（heuristic | multim）。
from trajectory_pipeline.executor.review.vlm_reviewer import (
    HeuristicVLMReviewer,
    VLMReviewInput,
    VLMReviewResult,
    VLMReviewer,
)
from trajectory_pipeline.executor.review.multim_vlm import (
    MultimVLMReviewer,
    build_reviewer,
)
from trajectory_pipeline.executor.review_queue import (
    VERDICTS,
    VERDICTS_SUFFIX,
    ReviewQueueError,
    apply_verdicts,
    auto_queue_path,
    collect as collect_reviews,
    dispatch_l6,
    prefill as rq_prefill,
    settle_same_site as rq_settle,
    verdicts_path_for,
    write_queue as write_review_queue,
    write_verdicts,
)
from trajectory_pipeline.executor.steps import search as search_step
from trajectory_pipeline.executor.steps.visit import visit_site
from trajectory_pipeline.assembler import (
    builder,
    contracts,
    failclosed,
    observation_view,
    pool,
    views,
)
from trajectory_pipeline.taskgen.sampler import W1_DEGENERATE_DIMS
from trajectory_pipeline.perception import questions
from trajectory_pipeline.perception.replay import (
    format_divergences, format_summary, replay_archive, summarize,
)
from trajectory_pipeline.common.atomic import write_json_atomic
from trajectory_pipeline.common.elements import element_name
from trajectory_pipeline.perception.base import Observation, Q
from trajectory_pipeline.perception.factory import build_perceptor, describe
# 增量二十六：L3 规则层独立判定（不调 LLM，单 obs body_text 全文扫描）。
# 与 L4 同 fail-closed 跳过；Question 不走 REGISTRY，由 L5 仲裁层消费。
from trajectory_pipeline.executor.arbitration import arbitrate as arbitrate_l5
from trajectory_pipeline.perception.rule_perceptor import RulePerceptor


def _reconfigure_stdio() -> None:
    """放宽 ``errors``，并在**非 tty** 时强制 UTF-8。

    两件事分开做，各有各的理由：

    ``errors="replace"``
        Windows 控制台默认 GBK——探针上的 ✅/⚠️ 曾把整条链带崩。

    ``encoding="utf-8"``（**仅非 tty**）
        重定向或走管道时 Python 按 locale 编码输出，也就是 cp936。实测
        ``cli check-archives > out.txt`` 写出的首字节是 ``0xB4 0xE6``
        （GBK 的「存」），按 UTF-8 读直接报错——**CI 日志、重定向文件、
        任何下游读档的脚本全是坏的**，而这些恰恰是没有控制台代码页、
        消费方是程序的场合。UTF-8 是那类场合唯一说得通的编码。

        tty 时**不改**：交互式 PowerShell 的当前编码本就正常，
        强行换掉会改变用户看到的渲染结果，那是他们的选择不是我们的。

    实测这条正是 :mod:`trajectory_pipeline.executor.integrity` 要区分的那
    类假象的来源之一：**终端渲染乱码 ≠ 存档内容坏了**，两者必须分开。
    """
    for stream in (sys.stdout, sys.stderr):
        if not hasattr(stream, "reconfigure"):
            continue
        try:
            piped = not stream.isatty()
        except (AttributeError, ValueError):      # 被 pytest 等换成无 isatty 的对象
            piped = True
        stream.reconfigure(
            errors="replace", **({"encoding": "utf-8"} if piped else {})
        )


def _make_circuit_breaker():
    """构造**批次级**熔断器（H-31 · all80 事故 P1-3）。

    ⚠️ **一个批次一个**：客户端是**每 task 一个**（见
    :func:`_make_perceptor`），而熔断要拦的是**整批**——
    all80 那 170 次 401 是**跨 6 条 task** 打空的，逐 task 计数拦不住。

    阈值读环境变量 ``TRAJECTORY_LLM_CIRCUIT_THRESHOLD``；
    **读不到就用源码默认值**（后端压根没配时，报错的是别处，
    这里不该先炸——「LLM 没配」与「LLM 配了但坏了」是两件事）。
    """
    from trajectory_pipeline.llm.client import (
        CIRCUIT_BREAKER_THRESHOLD,
        CircuitBreaker,
        LLMConfig,
    )
    threshold = CIRCUIT_BREAKER_THRESHOLD
    try:
        threshold = LLMConfig.from_env().circuit_breaker_threshold
    except Exception:
        pass
    return CircuitBreaker(threshold)


def _make_perceptor(args: argparse.Namespace, title: str, breaker=None):
    """构造该 task 的感知器。**每个 task 一个**。

    ``title`` 进构造参数是因为判断点 ① 需要目标片名——它是**任务的属性**，
    不在 ``Observation`` 里（那是页面的属性）。塞进 Observation 会污染事实层
    （P1 存档的观察字段会多出不属于页面的东西）。

    ``breaker`` 是**批次级**熔断器（H-31）——不给就各自熔断各自的，
    跨 task 的连续失败拦不住。
    """
    return build_perceptor(mode=getattr(args, "perceptor", None),
                           target_title=title, breaker=breaker)


def _make_rationale_writer(breaker=None):
    """构造 rationale 生成器。**没有可用后端时返回 ``(None, 原因)``。**

    ``None`` 的含义是「这一步没长出来」，不是「跑过了且没问题」——
    组装期据此把闸门记 ``not_run``。**绝不静默合成一段占位文字**：
    那会让闸门跑在一段没人写过的文本上，结论全部失真。

    这里 ``return None`` 而 ``raise`` 是刻意的，与 ``--perceptor auto``
    的口径一致：W1 规则版批次必须在没有后端的机器上能跑通。
    **但原因必须带回来**——只返回 ``None`` 而不说是为什么，
    就会重现「能力不可用」那个症状：报表上只看到闸门全批
    ``not_run``，没人知道是没配后端还是代码坏了。

    ``breaker`` 是**批次级**熔断器（H-31）——writer 的调用同样会吃 401，
    而 all80 那批的 rationale 就是 401 期间写的。
    """
    try:
        from trajectory_pipeline.llm.client import LLMClient, LLMConfig
        from trajectory_pipeline.rationale import writer as rationale_writer
    except ImportError as exc:
        return None, f"import 失败 {type(exc).__name__}: {exc}"
    try:
        cfg = LLMConfig.from_env()
    except Exception as exc:                     # 未配齐或配置不合法
        return None, f"LLM 后端不可用 {type(exc).__name__}: {exc}"

    client = LLMClient(cfg, breaker=breaker)
    # 写动机与写反思**各用一个客户端**（P0-1/P0-4）：搜索阶段两次补记
    # 与分类并发（``asyncio.to_thread``），共用客户端会让 ``last_*``
    # 账本读数互相覆盖——账上就会把一个调用的耗时/ token 记到另一个上。
    #
    # ⚠️ **两个客户端共享同一个熔断器**（H-31）：它们打的是**同一个
    # 后端**⇒ 同一个 key 坏了就是两个都坏 ⇒ 分开熔断等于让 401 从
    # writer 那条路继续漏出去。
    reflect_client = LLMClient(cfg, breaker=breaker)

    def _stat(client_: LLMClient) -> dict[str, Any]:
        """把**刚刚那次**调用折成 ``llm_calls[]`` 的一行（不含 caller/时间）。

        公共字段取自 :func:`trajectory_pipeline.llm.client.call_ledger_fields`
        ——与感知层 / 精炼**同一份口径**（各自抄一遍早晚会漂）。
        """
        from trajectory_pipeline.llm.client import call_ledger_fields

        return {"model": cfg.model, **call_ledger_fields(client_)}

    def write(**kw):
        """薄适配：把 :class:`WriteResult` 折成 P1 里落盘的形状。

        **三态原样透传**（靠 ``WriteResult.to_json``）：``written`` 带
        ``rationale`` 文本；``unavailable`` / ``empty`` 的 ``rationale`` 是
        ``None`` 并带 ``reason``——**文本位置留空**，因为「模型这轮没说话」
        与「有文本但被红线拒写」在下游必须分得开（前者不该进负样本池，
        后者更不该）。这里不做任何判定：**闸门在组装期跑**。

        ``write.last_call`` 是本次调用的成本读数，由 orchestrator 在
        调用返回后读走并落进 ``RunRecord.llm_calls``——写在这里而不是
        让 :class:`WriteResult` 直接带 caller，是因为 caller 是调用点的
        语义（搜索页 / 站点步 / 中间页），writer 自己不知道。
        """
        result = rationale_writer.write_one(client, **kw)
        write.last_call = _stat(client)   # type: ignore[attr-defined]
        return result.to_json()

    def reflect(**kw):
        """终局反思入口（INC46）。落 unit 级 ``reflection`` 键。

        与 ``write`` **同形状**（都是 :meth:`WriteResult.to_json`），
        于是 P1 里的 ``reflection`` 与 ``steps[i].rationale`` 同构，
        组装期用同一套代码读。

        挂成属性而不是让 ``write`` 自己分派：逐步入口的 kwargs 里没有
        能区分「这是第几步」的东西，靠参数嗅探去分派等于把两个语义
        不同的调用塞进一个签名，而「本步观察能不能喂」正是 INC46 要
        钉死的那条区别。
        """
        result = rationale_writer.write_reflection(reflect_client, **kw)
        reflect.last_call = _stat(reflect_client)  # type: ignore[attr-defined]
        return result.to_json()

    def close() -> None:
        client.close()
        reflect_client.close()

    write.last_call = {}                # type: ignore[attr-defined]
    reflect.last_call = {}              # type: ignore[attr-defined]
    write.reflect = reflect             # type: ignore[attr-defined]
    write.close = close                 # type: ignore[attr-defined]
    write.model = cfg.model             # type: ignore[attr-defined]
    return write, ""


def _describe_rationale(writer, why: str) -> str:
    """把 writer 的有无**连同原因**明写出来。

    没有它时闸门是 ``not_run``，而报表上「没跑」与「跑过且通过」长得很像——
    这条口径与判断点 ① 的 fail-closed 是同一个道理：**能力不可用要说出来**。
    """
    if writer is None:
        return f"不可用（{why}）—— **不生成 rationale**，闸门记 not_run（≠ 通过）"
    return f"已接上（{writer.model}）"


def _make_agent_backend(breaker=None, budget=None):
    """组装 agent 模式的后端四件套。**没有可用后端时返回 ``(None, 原因)``**。

    与 :func:`_make_rationale_writer` 同款形状：不说原因的话，报表上只看
    到这批「没灰度」，没人知道是没配后端还是代码坏了（能力不可用
    必须说出来，理由见 :func:`_describe_rationale`）。

    ⚠️ 它立在**本文件**而不是 ``executor`` 里：:class:`AgentBackend` 装的是
    LLM 客户端与 llm 侧的解析器，而 ``executor`` 不 import ``llm``
    （01-架构总览 L26-50）。本文件是唯一能同时看见两边的边界层——
    ``_make_rationale_writer`` 也是为了同一条边而活在这里。

    ``breaker`` 是**批次级**熔断器（H-31）。⚠️ **升配后端用自己那个**：
    它是**另一台机器另一份凭据**——主后端 401 不代表升配也坏了
    （把两个后端塞进同一个熔断器 ⇒ 主后端一坏就连升配一起掐死）。
    """
    try:
        from trajectory_pipeline.llm import schema_parse
        from trajectory_pipeline.llm.client import LLMClient, LLMConfig
    except ImportError as exc:
        return None, f"import 失败 {type(exc).__name__}: {exc}"
    try:
        cfg = LLMConfig.from_env()
    except Exception as exc:                     # 未配齐或配置不合法
        return None, f"{type(exc).__name__}: {exc}"
    try:
        # §3.5 G2（A2a-4）：升配三键全没配 → None（无升配，不 fail）；
        # 配了一半 → LLMUnavailable，与主后端同一条「缺件即报错」纪律——
        # 静默当无升配处理，那一半配置就成了没人读的尸体。
        esc_cfg = LLMConfig.escalate_from_env(base=cfg)
    except Exception as exc:
        return None, f"升配后端配置不合法：{type(exc).__name__}: {exc}"

    return (
        AgentBackend(
            client=LLMClient(cfg, breaker=breaker),
            # 与 :func:`agent_loop` docstring 里点名的生产侧解析器同款：
            # 剥 ``<think>`` → 抠 JSON。解析器**注入**而不是在 executor
            # 里 import，是为了让格式契约（schema）留在 loop 侧、
            # 文本解析留在 llm 侧（见 agent_loop 模块 docstring）。
            json_of=lambda raw: schema_parse.extract_json(
                schema_parse.strip_think(raw)
            ),
            escalate=LLMClient(esc_cfg) if esc_cfg is not None else None,
            budget=budget if budget is not None else AgentBudget(),
        ),
        "",
    )


def _budget_from_args(args) -> AgentBudget:
    """把 ``--max-steps`` 解析为预算；缺省使用 AgentBudget 默认值。"""
    steps = getattr(args, "max_steps", None)
    if steps is None:
        return AgentBudget()
    if steps <= 0:
        raise ValueError(
            f"--max-steps 必须是正数，收到 {steps!r}。0 或负数会产出"
            "「一步都没走、看起来正常的空批」"
        )
    return AgentBudget(max_steps=steps, max_llm_calls=max(1, int(steps * 1.5)))


def _max_steps_from_args(args) -> int | None:
    """返回 ``--max-steps`` 原值；None 表示使用 AgentBudget 默认预算。"""
    return getattr(args, "max_steps", None)


def _describe_agent(backend) -> str:
    """把 agent 后端的状态写清楚。**升配配没配都要写在明面上**——
    「未配置」与「已配置」在报表上不写出来，读的人就会默认它是配好的
    （能力不可用必须说出来，理由见 :func:`_describe_rationale`）。"""
    model = getattr(getattr(backend.client, "cfg", None), "model", "?")
    esc = getattr(backend, "escalate", None)
    if esc is None:
        return f"已接上（{model}；升配后端=未配置，EscalateModel 只落事件）"
    esc_model = getattr(getattr(esc, "cfg", None), "model", "?")
    return f"已接上（{model}；升配后端={esc_model}）"


def _resolve_executor(requested: str | None = None,
                      breaker=None, budget=None) -> tuple[str, Any, str]:
    """构造期解析执行器模式：``(mode, backend, 打印文案)``。

    优先级（A3-1 转正）：``--executor-mode``（run 子命令参数）>
    ``TRAJECTORY_EXECUTOR_MODE``（私有环境变量，A3 结束后撤）> 默认
    ``scripted``。两条门同一套缺件纪律——

    **缺件即报错，不猜**（与 ``--perceptor llm`` 未配后端报错同款口径）：
    agent 模式没有后端时若静默退回 scripted，那一批在存档上写的是
    ``executor_mode="scripted"``，于是「agent 批失败了 40%」会被读成
    「scripted 跑得好好的」——配置错误伪装成一次成功的灰度。
    """
    try:
        mode = requested if requested is not None else configured_mode()
    except ValueError as exc:
        return "", None, f"[FAIL] {exc}"
    via = "--executor-mode" if requested is not None else ENV_EXECUTOR_MODE
    if mode != AGENT:
        return mode, None, (
            f"executor = scripted（经 {via}；agent 模式用 "
            f"--executor-mode agent 切——需配齐 TRAJECTORY_LLM_*）"
        )
    backend, why = _make_agent_backend(breaker, budget)
    if backend is None:
        return "", None, (
            f"[FAIL] 要 agent 模式（经 {via}），但 agent 后端不可用：{why}。"
            f"要么配齐 TRAJECTORY_LLM_*，要么显式用 scripted 跑"
            f"（agent 模式没有后端时不会静默退回——那会让配置错误"
            f"伪装成一次成功的灰度）。"
        )
    return mode, backend, f"executor = agent（经 {via}；{_describe_agent(backend)}）"


async def cmd_run(args: argparse.Namespace) -> int:
    if args.plan:
        return await _run_plan(args)
    return await _run_manual(args)


def _positive_float(raw: str) -> float:
    """argparse 的 ``type``：只收**正的有限小数**。

    超时是 0 或负数没有业务含义——而它一旦被放行，那批会「立刻超时」，
    产出的是**看起来正常的空批**。缺省即报错，不猜。
    """
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"不是数字：{raw!r}") from None
    if value != value:                      # NaN
        raise argparse.ArgumentTypeError(f"不是数字：{raw!r}")
    if value in (float("inf"), float("-inf")):
        raise argparse.ArgumentTypeError(f"必须是有限数：{raw!r}")
    if value <= 0:
        raise argparse.ArgumentTypeError(f"必须大于 0：{raw!r}")
    return value


def _per_site_timeout(args: argparse.Namespace) -> float:
    """返回单站超时；未传参数时使用 RunConfig 默认值。"""
    value = getattr(args, "per_site_timeout", None)
    if value is None:
        return RunConfig.per_site_timeout_s
    return float(value)


def _archive_root(args: argparse.Namespace) -> Path | None:
    """P1 存档的**根**（``--out`` 没给就是默认根）。

    ⚠️ **不带 subdir**——``mediabrowse`` 的存档落在 ``<root>/mediabrowse/``，
    而 L6 派发队列要跟**根**平级（``<root>/review_auto/``）：队列落进存档
    自己的子目录，就与 P1 存档分家了（派发项找不到 = 静默失效）。

    2026-11-10（H-28）：原先队列一律落 ``DEFAULT_ROOT``，于是 ``--out``
    指到别处时**队列仍写生产产物目录**——测试里就等于往生产目录写文件，
    而测试照绿（盘上积了 2218 个 pytest 残留）。
    """
    return Path(args.out) if args.out else None



#: ⚠️ **旧 camoufox 那支的「起浏览器重试一次」已随实现一起退场**
#: （2026-10-26 换 camofox）。那个重试是为**偶发的浏览器启动超时**
#: 设计的（短到不打断批次节奏，长到让上一个浏览器进程的崩溃渲染
#: 把资源放掉）；camofox 侧起不来只有「适配器不可执行」与
#: 「REST 服务没起」两种原因，**重试只是把同一个错误拖成两遍**。
#: ⇒ **韧性改在批次层做**：一条起浏览器失败只毁那一条，其余照跑
#: （见 ``executor/cli.py`` 的 ``_run_plan`` / ``_run_manual``）。
#:
#: 留这一段注释是为了让下一个改这里的人**知道曾经有过重试、为什么
#: 现在没有**——而不是以为「漏了重试」。


def _describe_failure(exc: BaseException) -> str:
    """把异常压成**一行人话**——给人看的那一列。

    **只描述，不吞**：调用方决定是记账（这一条跳过、其余继续）还是中止
    （整批停）。取类型名 + 第一行：完整 traceback 留给真要查的人，
    别把批次的输出刷成一片红。
    """
    text = str(exc).strip()
    head = text.splitlines()[0] if text else ""
    name = type(exc).__name__
    line = f"{name}: {head}" if head else name
    return line[:240]


#: camofox 执行层的**缺件说明**（2026-10-26）。缺的是 **MCP 适配器可执行
#: 文件**——浏览器本身由上游的 REST 服务持有，本仓库不装浏览器。
_CAMOFOX_MISSING_HINT = (
    "装适配器：npm i -g @askjo/camofox-browser-mcp"
    "（或 cd camofox-browser/mcp && npm link），"
    "也可设 CAMOFOX_MCP_EXE=<绝对路径>；"
    "另外 REST 服务要单独起（cd camofox-browser && npm start，默认端口 9377）"
)


def _execution_layer_missing_reason(kind: str) -> str:
    """执行层的**依赖**不在盘上吗？返回可读理由，``""`` = 在。

    **缺件即报错，不猜**——与 ``OBSCURA_EXE``、``TRAJECTORY_LLM_*``
    同一条纪律：能力不可用时**当场说清缺什么**，而不是让批次跑起来
    再逐条失败。那样刷出来的一屏 ImportError 会被读成「站点的问题」，
    而真相是「这条执行层根本没装」。

    只查 **camofox**：obscura 侧的缺件（``OBSCURA_EXE``）由
    :meth:`McpClient.from_env` 自己报，那条路径已经写好了。

    查的是「**适配器可执行文件在不在**」（``CAMOFOX_MCP_EXE`` 指向的文件，
    或 PATH 上的 ``camofox-browser-mcp``），**不查 REST 服务**——那要连一次
    网才知道，归 :meth:`CamofoxSession.launch` 的预检（它把「服务没起」与
    「站点有问题」分开，报错也分开）。
    """
    if kind != "camofox":
        return ""
    import os
    import shutil
    from pathlib import Path

    from trajectory_pipeline.executor.browser.camofox_session import (
        CAMOFOX_EXE_DEFAULT,
        CAMOFOX_EXE_ENV_VAR,
    )

    exe = (os.environ.get(CAMOFOX_EXE_ENV_VAR, "") or "").strip()
    if exe:
        if Path(exe).exists():
            return ""
        return (
            f"camofox 执行层不可用：{CAMOFOX_EXE_ENV_VAR} 指向的文件不存在"
            f"（{exe}）。{_CAMOFOX_MISSING_HINT}"
        )
    if shutil.which(CAMOFOX_EXE_DEFAULT):
        return ""
    return (
        f"camofox 执行层不可用：PATH 上找不到 {CAMOFOX_EXE_DEFAULT!r}，"
        f"也没设 {CAMOFOX_EXE_ENV_VAR}。{_CAMOFOX_MISSING_HINT}"
    )


async def _launch_camofox() -> Any:
    """起一个 camofox 会话。**唯一的 launch 入口**（测试可打桩）。

    ⚠️ 为什么单列一支：``CamofoxSession.launch`` 会**真的起一条 stdio 通道**
    并连一次 REST 服务。测试若走生产链默认（camofox）就会在测试里
    连网 + 起进程——慢、且被 ``pytest-socket`` 拦成红。

    单列一个函数不是为了让生产代码好写，是为了让**测试有一个可打桩的缝**：
    测试打桩 ``cli._launch_camofox``，就不用真起浏览器。

    另一个更根本的缝在**调用方**：测试应当显式钉住 ``--driver obscura``
    （它本来就在 monkeypatch ``cli.make_driver``），而不是靠默认值碰巧
    不联网。**默认值变了，测试就该显式钉住驱动**——这是这次切换的教训。

    ⚠️ **不重试**（与 camoufox 那支不同）：camofox 侧起不来只有两种原因——
    **适配器不可执行**（缺件，重试没用）或 **REST 服务没起**（重试也没用，
    要人去起服务）。camoufox 那次「重试一次」是因为撞到过**偶发**的
    浏览器启动超时；camofox 这条链上没有那个偶发因素，重试只是把同一个
    错误拖成两遍。
    """
    from trajectory_pipeline.executor.browser.camofox_session import CamofoxSession

    return await CamofoxSession.launch()


@asynccontextmanager
async def _driver_for_run(kind: str, *, shared: Any = None,
                          collect_element_basis: bool = False):
    """一次 Run 的执行层句柄（P5）。**两种实现两种生命周期**：

    - ``obscura``：整批复用一条 MCP 连接上的驱动（``shared``）。P5 之前就是
      这样，**一行行为都不改**——把连接改成每 Run 一条，是另一件事，不该混在
      换执行层这一批里。
    - ``camofox``：**一个 Run 一次 launch**（设计方案 04 §4.3）——身份、
      指纹、cookie 全随 Run 重建。跨 Run 复用会把上一部作品的会话状态带进
      下一条样本，而归因要的正是「这一条样本是在哪个身份下采到的」。
      launch 失败**抛**（``DriverError`` / 上游连接异常）——那是能力问题，
      由调用方决定整批是否继续，不在这里吞。

    ⚠️ **无头/有头不由本仓库决定**（2026-10-26）：camofox 的浏览器由上游
    REST 服务持有，本仓库只发 MCP 调用。所以 ``--headful`` 这个开关
    **已作废**（传了会当场报错），而不是「传了也没人看」。

    ``collect_element_basis`` 传给 camofox 分支的驱动；obscura 分支的驱动是
    批次级共享的（``shared``），采集开关在**造它的时候**就定下了（见
    ``_run_manual`` / ``_run_plan``）——共享对象的开关不能逐 Run 改。

    认不出的 ``kind`` 由 :func:`make_driver` 抛 ``ValueError``，本函数不预判。
    """
    if shared is not None:
        yield shared
        return
    session = await _launch_camofox()
    try:
        yield make_driver(kind=kind, camofox_session=session,
                          collect_element_basis=collect_element_basis)
    finally:
        await session.close()


@asynccontextmanager
async def _probe_driver(kind: str, *, collect_element_basis: bool = False):
    """探针工具的驱动会话：**整批一条**。

    与 :func:`_driver_for_run` 的区别是**粒度**，不是实现：

    - :func:`_driver_for_run`：**一个 Run 一次 launch**（生产链，每 task 一个
      Run）——身份、指纹、cookie 全随 Run 重建，跨 Run 复用会把上一部作品
      的会话状态带进下一条样本。
    - 本函数：**一条命令跑一批 URL**（``probe`` / ``proberun`` /
      ``mediabrowse`` 都是这个形态）。每 URL 启一次浏览器要秒级 launch，
      慢到不可接受 ⇒ 整批复用一条会话。

    ⚠️ **两种实现的会话纪律相反**（obscura 一条 MCP 连接 / camofox 一次
    launch），但**「一条命令一条会话」对两者都成立**——obscura 本来就是
    整批复用一条连接。

    认不出的 ``kind`` 由 :func:`make_driver` 抛 ``ValueError``，本函数不预判。
    """
    if kind == "obscura":
        client = McpClient.from_env()
        async with client:
            yield make_driver(client, kind="obscura",
                              collect_element_basis=collect_element_basis)
        return
    session = await _launch_camofox()
    try:
        yield make_driver(kind=kind, camofox_session=session,
                          collect_element_basis=collect_element_basis)
    finally:
        await session.close()


def _note_close_failures(
    driver: Any,
    failed: list[tuple[str, str]],
    *,
    key: str,
    label: str,
    rec: RunRecord | None = None,
) -> None:
    """**会话收尾的失败必须上报**（2026-11-11，all80 事故 P0-2 · 缺口 B）。

    关不掉的页**仍然占着上游 tab 配额**（实测配额 = 100，跨 session 全局）
    ⇒ 下一批从更低的余量起步 ⇒ 进失败清单（⇒ **退出码非 0**）
    + 进该条的 ``warnings``（⇒ 存档里看得见）。

    ⚠️ **成功与失败两条路都要调**（缺口 B）：原来这个检查只在
    「run 正常收口」之后做 ⇒ 而**恰恰是 run 失败的时候**（执行层炸了）
    最可能有关页失败 ⇒ 那一路直接 ``continue`` 跳过 ⇒ 关页失败
    **不进失败清单** ⇒ 下一批从更低的余量起步且**无痕**。

    ⚠️ **调用时机**：必须在**会话已经收尾之后**调——``close_failures``
    是 ``session.close()`` 跑完才有的读数（关页失败在那一刻才被记下）。
    ⇒ 调用点必须在驱动上下文**退出之后**。

    ⚠️ **``rec`` 给了才写 warnings**：失败的那条**不落盘**（没有存档可写），
    只进失败清单 + 日志。
    """
    close_failures = tuple(getattr(driver, "close_failures", ()) or ())
    if not close_failures:
        return
    detail = "；".join(close_failures[:3])
    if rec is not None:
        rec.warnings.append(
            f"会话收尾失败：{len(close_failures)} 张页没关掉"
            f"（仍占上游 tab 配额）: {detail}"
        )
    failed.append((key, f"会话收尾失败 {len(close_failures)} 张页"))
    print(f"[FAIL] {label}：会话收尾失败"
          f"（{len(close_failures)} 张页没关掉，仍占上游配额）")


async def _run_manual(args: argparse.Namespace) -> int:
    """手工路径：``--task-id`` + ``--title``。**不带 provenance**。

    这条路径的存档 ``provenance`` 为空——含义是「不是 taskgen 跑的」。
    要切片出分就得走 ``--plan``。

    ⚠️ **``--title`` 缺失即报错，不拿 ``--task-id`` 顶替。**
    实测踩过的坑（2026-10-09）：少了 ``--title`` 就跑 ``T001 在线观看``，
    搜回来的是**轮胎** T001（泰坦途 Turanza 的胎压监测系统），
    于是判断点 ① 交出 6 条 ``not_play_site``，每条理由都写得
    像模像样——「T001（泰坦途）轮胎商品详情页，非影视作品观看页」。
    整批 6 条负样本、0 条成功、**一条异常日志都没有**，而每一条都是垃圾。

    这是**最贵的一种静默**：它不报错、不空转、产出的每条记录自身自洽，
    读存档时看到的只是一份「模型很有道理」的拒绝记录。
    片名是判断点 ① 的唯一判据来源（见 ``llm_perceptor`` 的
    ``_title_link_sufficiency``），拿编号冒充片名等于让这道题
    在一个错误的前提上自信作答——与 ``OBSCURA_EXE``、LLM 后端配置
    同一条纪律：**缺件即报错，不猜**。
    """
    if not args.title:
        print(f"[FAIL] 缺 --title。{args.task_id} 是**任务编号**不是作品名，"
              f"拿它当片名会搜到编号里的词（实测：T001 → 轮胎 T001），"
              f"而每一批错误素材都不会报错。"
              f"要么 --title <作品名>（可重复），要么 --plan <plan.json>。")
        return 2

    # ── **agent 模式缺用户原话 ⇒ 当场退**（A，H-57，2026-11-27）──────
    # 手工路径没有 persona，``user_prompt`` 恒为空串（见下方 ``orch.run``
    # 调用处的注释）。这在 scripted 模式只是「少一件」，在 **agent 模式**
    # 却是**产出不可用**：agent 的任务指令由用户诉求驱动，没有诉求这条
    # 轨迹学的是「没人问也自己去搜片名」，而 system prompt 又写着
    # 「拿到用户的诉求」⇒ 上下文自相矛盾。
    #
    # ⚠️ **在这里挡，不在组装期挡**：组装期的门禁（``builder`` 的
    # ``user_prompt_missing``）只管「不进训练集」，而那时候**浏览器已经
    # 跑完了**——每条手工 agent 轨迹都要白跑一遍才发现。与 ``--title``
    # 缺省即报错同一条纪律：**开浏览器之前**把配置错挡掉。
    #
    # ⚠️ **不拿 title 补**：补出来的是用户没说过的话（persona 的指代
    # 方式正是要测的偏差）⇒ 伪造用户轮次，比缺更坏。
    mode_hint = getattr(args, "executor_mode", None)
    if mode_hint is None:
        try:
            mode_hint = configured_mode()
        except ValueError:
            mode_hint = None      # 坏值交给 _resolve_executor 报（它口径更全）
    if mode_hint == AGENT and not str(getattr(args, "user_prompt", "") or "").strip():
        print(f"[FAIL] agent 模式下缺用户原话（--user-prompt 为空）。"
              f"手工路径没有 persona 渲染的提问 ⇒ ``user_prompt`` 会写成"
              f"空串 ⇒ P2/T 的六件套第 ③ 件恒空，而这次**浏览器已经白跑**。"
              f"agent 轨迹必须由用户诉求驱动：要么走 ``gen`` 出计划再 "
              f"``--plan``，要么显式给 ``--user-prompt <用户原话>``。"
              f"（不拿 --title 补——那句是用户没说过的话。H-57）")
        return 2

    kind = getattr(args, "driver", DEFAULT_KIND)
    # **缺件即报错，不猜**（与 ``OBSCURA_EXE`` 同一条纪律）：执行层的依赖
    # 不在 ⇒ 整批都跑不成。而逐条失败只会刷一屏 ImportError，
    # 让人误读成「站点的问题」——**那是能力问题，不是数据问题**。
    # 这里当场退 2（配置错），**不启动批次**。
    missing = _execution_layer_missing_reason(kind)
    if missing:
        print(f"[FAIL] {missing}")
        return 2
    client = None
    if kind == "obscura":
        try:
            client = McpClient.from_env()
        except RuntimeError as exc:
            print(f"[FAIL] {exc}")
            return 2

    titles = [t.strip() for t in args.title]
    # ⚠️ **熔断器必须先于 agent backend 造**（H-31）：backend 里装着
    # LLM 客户端，而客户端要挂同一个批次级熔断器。
    breaker = _make_circuit_breaker()
    # 执行器模式在**构造期**定下（``executor.mode`` 的纪律）：模式是
    # 批次级属性，不该等跑到某个候选才决定。解析先于 RunConfig 构造——
    # 模式的产地是 RunConfig（A3-1 转正），backend 随模式一起在这里备好。
    mode, agent_backend, banner = _resolve_executor(
        args.executor_mode, breaker, _budget_from_args(args)
    )
    if not mode:
        print(banner)
        return 2
    cfg = RunConfig(
        engine=args.engine,
        max_candidates=args.max_candidates,
        max_chars=args.max_chars,
        stop_after_success=args.stop_after_success,
        max_per_host=args.max_per_host,
        discovery_path=args.discovery_path,
        max_intermediates=args.max_intermediates,
        max_referral_links=args.max_referral_links,
        agent_max_steps=_max_steps_from_args(args),
        executor_mode=mode,
        # 单站超时（2026-10-22 起暴露到 CLI）。**不传就用源码默认值**——
        # 落进 run_config 是 B-4 唯一的时限判据，不落盘等于没有判据。
        per_site_timeout_s=_per_site_timeout(args),
    )
    archive = P1Archive(_archive_root(args))
    records = []
    # 熔断器（**批次级**，上面已造好）传给每一个 LLM 出口：
    # rationale writer / 反思 / 感知层 / agent 主后端。
    writer, why = _make_rationale_writer(breaker)
    print(f"rationale = {_describe_rationale(writer, why)}")
    print(banner)

    async with AsyncExitStack() as batch:
        shared = None
        if client is not None:
            client = await batch.enter_async_context(client)
            print(f"server = {client.info.name} {client.info.version} "
                  f"({client.info.tool_count} tools)")
            # obscura：整批一条连接复用（P5 前就是这条路径，行为不变）
            # **kind 必须显式写 obscura**：这条分支只在 ``kind == "obscura"``
            # 时才走到（client 是 McpClient），而 DEFAULT_KIND 已是 camofox
            # ——不写就会拿 obscura 的连接去造 camofox 的驱动。
            shared = make_driver(
                client,
                kind="obscura",
                collect_element_basis=getattr(args, "element_basis", False),
            )
        print(f"driver = {kind}")
        # 同 _run_plan：**一条没跑成不毁整批**（2026-10-26）。
        failed: list[tuple[str, str]] = []
        for title in titles:
            # **每个 task 一个 perceptor**：LLM 版的判断点 ① 需要目标片名，
            # 而片名是任务的属性不是页面的属性，靠构造注入。
            perceptor = _make_perceptor(args, title, breaker)
            print(f"perceptor = {describe(perceptor)}")
            # camofox 面**一个 Run 一次 launch**（见 _driver_for_run）；
            # obscura 面复用批次驱动，yield 的就是同一个对象。
            #
            # ⚠️ **失败路径也要看得见关页失败**（2026-11-11，缺口 B）：
            # ``rec`` 初始为 ``None`` ⇒ 失败那条不落盘；成功那条才 append。
            rec: RunRecord | None = None
            driver = None
            async with AsyncExitStack() as task_stack:
                try:
                    driver = await task_stack.enter_async_context(
                        _driver_for_run(
                            kind, shared=shared,
                            collect_element_basis=getattr(
                                args, "element_basis", False),
                        )
                    )
                except ValueError:
                    raise          # 配置错误——当场抛，不降级
                except Exception as exc:
                    failed.append((f"{args.task_id} {title}",
                                   _describe_failure(exc)))
                    print(f"[FAIL] [{args.task_id}] {title}：浏览器没起来"
                          f"（{_describe_failure(exc)}）——本条跳过，继续下一条")
                    traceback.print_exc()
                    continue
                orch = Orchestrator(driver, perceptor, cfg,
                                    rationale_writer=writer,
                                    agent_backend=agent_backend)
                print(f"\n[{args.task_id}] {title}")
                try:
                    # 手工路径**默认**没有 persona 渲染的提问 ⇒ 留空串
                    # （含义与 provenance 空 dict 相同）。⚠️ 但 agent 模式
                    # 下空串是**产出不可用**，已在入口处挡掉（H-57）——
                    # 这里只有显式给了 ``--user-prompt`` 才会有值。
                    rec = await orch.run(
                        args.task_id, title,
                        user_prompt=str(getattr(args, "user_prompt", "") or ""),
                        provenance={"output_contract": dict(contracts.output_contract(args.task_id) or {})},
                    )
                except DriverSessionError as exc:
                    # ⚠️ **执行层故障**（2026-11-11，all80 事故 P0-1）：
                    # 坏的是我们这一侧 ⇒ 这一条**没跑成** ⇒ 不落盘 + 退出码非 0。
                    failed.append((f"{args.task_id} {title}",
                                   _describe_failure(exc)))
                    print(f"[FAIL] [{args.task_id}] {title}：执行层故障"
                          f"（{_describe_failure(exc)}）"
                          "——**这一条没跑成、不落盘**")
                    traceback.print_exc()
                    rec = None
                except Exception as exc:
                    failed.append((f"{args.task_id} {title}",
                                   _describe_failure(exc)))
                    print(f"[FAIL] [{args.task_id}] {title}：这一条没跑成"
                          f"（{_describe_failure(exc)}）——继续下一条")
                    traceback.print_exc()
                    rec = None
            # ⚠️ **这里已经出了驱动上下文** ⇒ ``session.close()`` 已跑完
            # ⇒ ``close_failures`` 才是最终读数。**成功与失败两条路都要看**
            # （缺口 B）：失败那条最容易有关页失败，而它原来直接
            # ``continue`` 跳过 ⇒ 下一批从更低的配额余量起步且**无痕**。
            # ⚠️ **两条路径都要写**：手工路径与计划路径是两个独立调用点。
            _note_close_failures(
                driver, failed,
                key=f"{args.task_id} {title}",
                label=f"[{args.task_id}] {title}",
                rec=rec,
            )
            if rec is None:
                continue
            # ⚠️ **熔断打开 ⇒ 这条判分不可信**（H-31）：标记要在
            # ``archive.write`` **之前**——写入路径读它决定要不要
            # 并池（并池是写入时的动作），标晚了就来不及了。
            _mark_judgement_untrusted(rec, breaker)
            records.append(rec)
            path = archive.write(rec, task_id=args.task_id, batch_id=args.task_id)
            _print_summary(rec, path)
            # 增量三十六：L6 人工触发器——run 路径末尾自动派发。
            # 与人工 cli review --write 共用同源判据（REVIEW_BRANCHES），
            # 但落到独立 jsonl（review_auto/l6_dispatch.jsonl）。
            _dispatch_l6_summary(rec, args.task_id, root=_archive_root(args))

    _print_batch_footer(records, failed=failed)
    # ⚠️ **判分不可信 ⇒ 退出码非 0**（H-31）：那几条**跑完了**，
    # 但判断点全程 fail-closed ⇒ 分支不是站点的性质 ⇒ 退出码 0
    # 会让「这批判分可用」与「这批判分被污染」长得一样。
    #
    # ⚠️ **不把它们塞进 ``failed``**：那份清单是「**没跑成**」，
    # 而它们跑完了——混进去会把「判分没跑成」读成「这条崩了」。
    if any(not getattr(r, "judgement_trustworthy", True)
           for r in records):
        return 1
    return 1 if failed else 0


async def _run_plan(args: argparse.Namespace) -> int:
    """计划路径：消费 ``gen --out`` 的产物。

    与手工路径的差别**只有三处**：检索式、用户原话、provenance 都来自计划。
    控制流一行没变——这是「可替换插件」纪律的验收点：
    换掉数据来源不应该让执行端变形。

    ⚠️ 三处里 ``user_prompt`` 最容易在重构中被当成冗余参数删掉
    （它看着像 ``search_query`` 的重复），而删掉的后果是**静默**的：
    P2 六件套第 ③ 件恒为空，P1 里看不出任何异常。
    """
    if args.title:
        print("[FAIL] --plan 与 --title 互斥：计划里的检索式与片名是配套的，"
              "用 --title 覆盖等于丢掉 persona 渲染的检索语义")
        return 2
    try:
        plan = load_plan(args.plan, include_unrewritten=args.include_unrewritten)
    except PlanError as exc:
        print(f"[FAIL] {exc}")
        return 2

    tasks = list(plan.tasks)
    if args.limit:
        tasks = tasks[: args.limit]

    _print_plan_header(plan, tasks, limited=bool(args.limit))
    if args.dry_run:
        print("\n--dry-run：不连浏览器、不落盘。")
        return 0
    if not tasks:
        print("\n没有可跑条目。先看上面的跳过明细，别把「全被跳过」"
              "读成「这批跑过了」。")
        return 1

    # 片名为空的条目**在开浏览器之前**挡掉。与手工路径同一条理由
    # （见 _run_manual 的注释）：顶替成 task_id 会产出一整批自洽而
    # 全错的素材，且不报任何错。这里把坏条目全列出来而不是第一个就退——
    # 一份坏计划通常不止一条坏，逐条报清楚比反复试省事。
    if any(t.retrieval_mode != "single_title" for t in tasks) and (
        getattr(args, "discovery_path", "direct") != "direct"
    ):
        print("[FAIL] 聚合和未知片名任务需要 agent 执行器及 direct 发现路径")
        return 2
    scoped_tasks = any(t.retrieval_mode != "single_title" for t in tasks)
    untitled = [t.task_id for t in tasks
                if t.retrieval_mode == "single_title" and not (t.title or "").strip()]
    if untitled:
        print(f"[FAIL] 计划里有 {len(untitled)} 条没有片名："
              f"{', '.join(untitled)}。"
              f"片名是判断点 ① 的唯一判据来源，拿 task_id 顶替会产出"
              f"自洽而全错的负样本，且不报错。重跑 gen 生成计划。")
        return 2

    kind = getattr(args, "driver", DEFAULT_KIND)
    # **缺件即报错，不猜**（与 ``OBSCURA_EXE`` 同一条纪律）：执行层的依赖
    # 不在 ⇒ 整批都跑不成。而逐条失败只会刷一屏 ImportError，
    # 让人误读成「站点的问题」——**那是能力问题，不是数据问题**。
    # 这里当场退 2（配置错），**不启动批次**。
    missing = _execution_layer_missing_reason(kind)
    if missing:
        print(f"[FAIL] {missing}")
        return 2
    client = None
    if kind == "obscura":
        try:
            client = McpClient.from_env()
        except RuntimeError as exc:
            print(f"[FAIL] {exc}")
            return 2

    # ⚠️ **熔断器必须先于 agent backend 造**（H-31）：backend 里装着
    # LLM 客户端，而客户端要挂同一个批次级熔断器。
    breaker = _make_circuit_breaker()
    # 执行器模式在**构造期**定下（``executor.mode`` 的纪律）：手工路径
    # 与计划路径在这里是同一套，换数据来源不该换执行链。解析先于
    # RunConfig 构造——模式的产地是 RunConfig（A3-1 转正）。
    mode, agent_backend, banner = _resolve_executor(
        args.executor_mode, breaker, _budget_from_args(args)
    )
    if not mode:
        print(banner)
        return 2
    if scoped_tasks and mode != AGENT:
        print("[FAIL] 聚合和未知片名任务需要 --executor-mode agent")
        return 2
    cfg = RunConfig(
        engine=args.engine,
        max_candidates=args.max_candidates,
        max_chars=args.max_chars,
        stop_after_success=args.stop_after_success,
        max_per_host=args.max_per_host,
        discovery_path=args.discovery_path,
        max_intermediates=args.max_intermediates,
        max_referral_links=args.max_referral_links,
        agent_max_steps=_max_steps_from_args(args),
        executor_mode=mode,
        # 单站超时（2026-10-22 起暴露到 CLI）。**不传就用源码默认值**——
        # 落进 run_config 是 B-4 唯一的时限判据，不落盘等于没有判据。
        per_site_timeout_s=_per_site_timeout(args),
    )
    archive = P1Archive(_archive_root(args))
    records = []
    # 熔断器（**批次级**，上面已造好）传给每一个 LLM 出口：
    # rationale writer / 反思 / 感知层 / agent 主后端。
    writer, why = _make_rationale_writer(breaker)
    print(f"rationale = {_describe_rationale(writer, why)}")
    print(banner)

    async with AsyncExitStack() as batch:
        shared = None
        if client is not None:
            client = await batch.enter_async_context(client)
            print(f"server = {client.info.name} {client.info.version} "
                  f"({client.info.tool_count} tools)")
            # obscura：整批一条连接复用（行为与 P5 前一致）
            # **kind 必须显式写 obscura**：这条分支只在 ``kind == "obscura"``
            # 时才走到（client 是 McpClient），而 DEFAULT_KIND 已是 camofox
            # ——不写就会拿 obscura 的连接去造 camofox 的驱动，**当场抛
            # ValueError**（"camofox 实现需要 CamofoxSession，未提供"）。
            # ⚠️ **手工路径与计划路径是两处独立调用点**，改一处漏一处
            # ⇒ 手工路径（``run --task-id``）不炸、计划路径（``run --plan``）
            # 炸，而后者才是批量生产入口。**两处都要写。**
            shared = make_driver(
                client,
                kind="obscura",
                collect_element_basis=getattr(args, "element_basis", False),
            )
        print(f"driver = {kind}")
        # ⚠️ **一条没跑成不许毁整批**（2026-10-26 实测踩到）：一次 launch
        # 超时就让 12 条计划只跑成 2 条，剩下 10 条**全丢**且不留痕。
        # 每条**独立记账**：起浏览器失败 ⇒ 记一条、跳到下一条。
        # 退出码仍是 1、失败清单照打——**不静默**，但也不拿一条拖死十条。
        failed: list[tuple[str, str]] = []
        for n, task in enumerate(tasks, 1):
            # 上面的检查已保证 title 非空，这里直接取
            title = task.title or ""
            # 每 task 一个：判断点 ① 要目标片名（构造注入，见 _make_perceptor）
            # camofox 面一个 Run 一次 launch（_driver_for_run）。
            #
            # ⚠️ **失败路径也要看得见关页失败**（2026-11-11，缺口 B）：
            # ``rec`` 初始为 ``None`` ⇒ 失败那条不落盘；成功那条才 append。
            rec: RunRecord | None = None
            driver = None
            async with AsyncExitStack() as task_stack:
                try:
                    driver = await task_stack.enter_async_context(
                        _driver_for_run(
                            kind, shared=shared,
                            collect_element_basis=getattr(
                                args, "element_basis", False),
                        )
                    )
                except ValueError:
                    # **配置错误**（实现名不认识 / 句柄没给）——当场抛。
                    # 把它降级成「这一条没跑成」会把「配错了」读成
                    # 「浏览器偶发失败」，而这两者的处置完全不同。
                    raise
                except Exception as exc:
                    failed.append((task.task_id, _describe_failure(exc)))
                    print(f"[FAIL] [{n}/{len(tasks)}] {task.task_id}："
                          f"浏览器没起来（{_describe_failure(exc)}）"
                          "——本条跳过，继续下一条")
                    traceback.print_exc()
                    continue
                orch = Orchestrator(driver, _make_perceptor(args, title, breaker),
                                    cfg,
                                    rationale_writer=writer,
                                    agent_backend=agent_backend)
                print(f"\n[{n}/{len(tasks)}] {task.task_id} | {task.persona_id} "
                      f"| {title}")
                try:
                    rec = await orch.run(
                        task.task_id, title,
                        search_query=task.search_query,
                        user_prompt=task.prompt_text,
                        provenance={
                            "output_contract": dict(contracts.output_contract(task.task_id) or {}),
                            **task.provenance,
                        },
                    )
                except DriverSessionError as exc:
                    # ⚠️ **执行层故障**（2026-11-11，all80 事故 P0-1）：
                    # 坏的是**我们这一侧**（会话失效 / 建页失败 / 上游配额
                    # 打满），那个站点**一次都没被试过** ⇒ 这一条**没跑成**。
                    #
                    # ⇒ 记失败清单 + **这一条不落盘**（退化壳不进
                    # ``output/pipeline/`` 顶层）+ **退出码非 0**。
                    # ⚠️ **一条失败只毁那一条**：下一条照跑
                    # （「一条没跑成不许毁整批」，2026-10-26 的刻意设计）。
                    failed.append((task.task_id, _describe_failure(exc)))
                    print(f"[FAIL] [{n}/{len(tasks)}] {task.task_id}："
                          f"执行层故障（{_describe_failure(exc)}）"
                          "——**这一条没跑成、不落盘**，继续下一条")
                    traceback.print_exc()
                    rec = None
                except Exception as exc:
                    # 同上：**能力不可用不中断采集**（浏览器中途崩了也算）。
                    # 代码 bug 也会落到这里——但它会**每条都犯**，于是失败
                    # 清单会列满整批 + 退出码 1，**不会被读成成功**。
                    failed.append((task.task_id, _describe_failure(exc)))
                    print(f"[FAIL] [{n}/{len(tasks)}] {task.task_id}："
                          f"这一条没跑成（{_describe_failure(exc)}）"
                          "——继续下一条")
                    traceback.print_exc()
                    rec = None
            # ⚠️ **这里已经出了驱动上下文** ⇒ ``session.close()`` 已跑完
            # ⇒ ``close_failures`` 才是最终读数。**成功与失败两条路都要看**
            # （缺口 B）：失败那条最容易有关页失败，而它原来直接
            # ``continue`` 跳过 ⇒ 下一批从更低的配额余量起步且**无痕**。
            _note_close_failures(
                driver, failed,
                key=task.task_id,
                label=f"[{n}/{len(tasks)}] {task.task_id}",
                rec=rec,
            )
            if rec is None:
                continue
            # ⚠️ **熔断打开 ⇒ 这条判分不可信**（H-31）：标记要在
            # ``archive.write`` **之前**——写入路径读它决定要不要
            # 并池（并池是写入时的动作），标晚了就来不及了。
            _mark_judgement_untrusted(rec, breaker)
            records.append(rec)
            try:
                path = archive.write(rec, task_id=task.task_id,
                                     batch_id=_plan_batch_id(plan))
            except CredentialLeak as exc:
                # ⚠️ **凭据闸门不许炸整批**（2026-10-28 实测踩到）：
                # 一条存档的内容命中凭据特征 ⇒ 拒绝写盘（**这条本身是对的**，
                # 凭据红线不容商量）⇒ 但异常从 ``archive.write`` 一路冒到
                # ``main`` ⇒ **整批 28 条只跑成 11 条**，剩下 16 条全丢、
                # 且不留痕（进程直接死 ⇒ 连失败清单都没有）。
                # ⇒ 记一条失败、继续下一条（与「浏览器没起来」同款处置：
                # **一条失败只毁那一条**）。
                #
                # ⚠️ **失败理由要说清是「内容」不是「能力」**：
                # 「浏览器没起来」是能力问题、换台机器可能就好；
                # 「内容命中凭据特征」是**采集结果本身**有问题
                # （真凭据 ⇒ 那条不该进语料；误报 ⇒ 闸门太紧），
                # 两者处置完全不同，混在一列里会被读成同一件事。
                failed.append((task.task_id, _describe_failure(exc)))
                print(f"[FAIL] [{n}/{len(tasks)}] {task.task_id}："
                      "内容命中凭据特征，已拒绝写盘（**这一条不落盘**）"
                      "——继续下一条")
                traceback.print_exc()
                continue
            _print_summary(rec, path)
            # 增量三十六：L6 自动派发——与 _run_manual 同口径。
            _dispatch_l6_summary(rec, task.task_id, root=_archive_root(args))

    _print_batch_footer(records, failed=failed)
    # ⚠️ **判分不可信 ⇒ 退出码非 0**（H-31）：那几条**跑完了**，
    # 但判断点全程 fail-closed ⇒ 分支不是站点的性质 ⇒ 退出码 0
    # 会让「这批判分可用」与「这批判分被污染」长得一样。
    #
    # ⚠️ **不把它们塞进 ``failed``**：那份清单是「**没跑成**」，
    # 而它们跑完了——混进去会把「判分没跑成」读成「这条崩了」。
    if any(not getattr(r, "judgement_trustworthy", True)
           for r in records):
        return 1
    return 1 if failed else 0


def _plan_batch_id(plan) -> str:
    """``--plan`` 跑出来的批次 id —— **优先取计划里的 ``batch_id``**，
    退回**计划文件名**；**不取** ``--task-id``。

    ``batch_id`` 是批次报表的切片键（见 ``RunRecord.batch_id`` 的说明）。
    而 ``run --plan`` 这条路上 ``args.task_id`` **从头到尾没被用过**，
    它的 argparse 默认值是 ``"T001"`` ⇒ 每一批**所有** task 的存档都写着
    ``batch_id="T001"``。实测（2026-10-26）12 实例那批：第一批存档里
    ``batch_id`` 就是 ``"T001"``，而那一批根本不含 T001 这个 task。

    后果不是崩溃，是**批次元数据退化成常数**：两批计划跑出来的存档在
    ``batch_id`` 上分不开，而「并池是写入时的动作、不记批次元数据就会
    把分布跳变读成『质量变好了』」正是纪律里写着的那条。

    **两段式**（2026-10-26）：计划里写了顶层 ``batch_id`` 就用它，没写就
    退回文件名（存量计划文件顶层只有 ``report`` 与 ``instances``）。
    为什么要显式字段：一份计划**分两次跑**（12 条里前 2 条跑完浏览器
    挂了，剩 10 条另起一份计划续跑）时，两份计划的**文件名不同**而
    **批次身份必须相同**——否则同一批被切成两批，批次元数据反而更糊。
    字段在 :mod:`executor.plan` 里（``LoadedPlan.batch_id``），
    **不在这个函数里猜键名**。
    """
    explicit = str(getattr(plan, "batch_id", "") or "").strip()
    if explicit:
        return explicit
    source = str(getattr(plan, "source", "") or "")
    return Path(source).stem if source else ""


def _print_plan_header(plan, tasks, *, limited: bool) -> None:
    """跳过明细**必须打印**——少跑的那些不留痕就等于没发生过。"""
    print(f"计划 {plan.source}")
    print(f"  文件内 {plan.total_in_file} 条 → 可跑 {len(tasks)} 条")
    if plan.skips:
        print(f"  跳过 {len(plan.skips)} 条：{plan.skip_summary()}")
        for s in plan.skips[:8]:
            print(f"      [{s.reason}] {s.task_id}（#{s.index}）{s.detail}")
        if len(plan.skips) > 8:
            print(f"      …另 {len(plan.skips) - 8} 条")
    if limited:
        print(f"  [warn] --limit 生效：只跑前 {len(tasks)} 条")
    rep = plan.report
    if rep:
        print(f"  采样记录：seed={rep.get('seed', '未记录')!r} "
              f"library={rep.get('library_digest', '?')[:12]} "
              f"模式={rep.get('by_mode')}")
    print(f"\n  {'#':>3} {'task_id':<8} {'persona':<28} {'检索式'}")
    for t in tasks[:10]:
        print(f"  {t.index:>3} {t.task_id:<8} {t.persona_id:<28} {t.search_query}")
    if len(tasks) > 10:
        print(f"  …另 {len(tasks) - 10} 条")
    print("  提示：真实浏览器每条约几十秒。跑长批之前建议先 --dry-run 看一眼。")


def _mark_judgement_untrusted(rec: RunRecord, breaker) -> bool:
    """熔断打开 ⇒ 这条 run 的**判分不可信**（2026-11-11，H-31）。

    ⚠️ **判分不可信 ≠ 没跑成**：这条 run 跑完了、动作流与观察都在，
    但**判断点全程 fail-closed** ⇒ 它记下的分支**不是站点的性质**，
    是「判不出来」。⇒ 它**不许进负样本池、不许进训练集**，
    但**证据本身要留着**（人工复核要看的就是它）。

    返回是否标记了（没熔断 ⇒ 不标记）。
    """
    if not getattr(breaker, "open", False):
        return False
    rec.judgement_trustworthy = False
    rec.warnings.append(
        f"{breaker.reason()}——**本条判分不可信**（判断点全程 fail-closed，"
        f"分支不是站点的性质）⇒ **不进负样本池、不进训练集**"
    )
    return True


def _print_batch_footer(records, failed=None) -> None:
    """批次小结。**失败清单必须打出来**。

    「没跑成」与「跑了但没成功」是**两件事**：前者是能力问题（浏览器没起来、
    这一条崩了），后者才是素材质量差。混在一起读会得出相反的结论——
    而失败的那几条**在存档里压根不存在**，不打印就等于没发生过。
    """
    total = len(records)
    ok = sum(1 for r in records if r.succeeded)
    scoped_pending = {
        id(r) for r in records
        if getattr(r, "provenance", {}).get("task_scope") in {"aggregate", "unknown_title"}
    }
    # 站点级成功数**另开一列**（13 号 §P0-3）：任务级与站点级是两个口径，
    # 混成一个数会让「先成功过、最后失败」的轨迹按成功记。
    site_ok = sum(r.site_success_count for r in records)
    site_total = sum(
        len(r.ledger.outcomes) if r.ledger is not None else 0 for r in records
    )
    blocked = [r for r in records if r.search_blocked]
    failed = list(failed or [])
    print(f"\n共 {total} 个 task，成功 {ok}")
    if total:
        print("  口径：单片名按站点结论和终局合同验收")
        if scoped_pending:
            print(f"  聚合和未知片名待复核：{len(scoped_pending)} 条")
        print(f"  站点级另计：{site_ok}/{site_total} 个站点结论成功"
              "（**别拿它当任务成功率**：一条轨迹可能中途成功、最后失败）")
    if failed:
        print(f"⚠️ **{len(failed)} 个 task 没跑成**（原因在下面）——"
              "这些**不算素材质量差**，是能力问题；"
              "它们在存档里压根不存在，不打出来就等于没发生过：")
        for task_id, detail in failed:
            print(f"  - {task_id}：{detail}")
        print("  ⇒ 续跑请另起一份计划（**带上同一个 batch_id**），"
              "别把没跑成的当成跑过。")
    if blocked:
        print(f"⚠️ 其中 **{len(blocked)}/{total} 个被反爬拦截**"
              f"（{Counter(r.search_blocked for r in blocked)}）——"
              f"这些一次搜索都没搜成，**不算素材质量差**。"
              f"加间隔或 `--engine bing` 重跑它们")
    # ⚠️ **判分不可信要与「素材质量差」分开说**（H-31）：LLM 熔断后
    # 判断点全程 fail-closed ⇒ 这几条的分支**不是站点的性质**。
    # 它们**跑完了**（所以不在「没跑成」清单里），但**不许并池**。
    untrusted = [r for r in records
                 if not getattr(r, "judgement_trustworthy", True)]
    if untrusted:
        print(f"⚠️ 其中 **{len(untrusted)}/{total} 个判分不可信**"
              "（LLM 熔断：判断点全程 fail-closed）——"
              "**这些不是素材质量差，是判分没跑成**："
              "它们的分支不代表站点性质，**已隔离、不进负样本池、不进训练集**。"
              "修好后端（多半是 key 或模型名）重跑它们。")
    if ok == 0 and not blocked:
        # 全 0 不一定是数据差，多半是 W1 的能力边界——直接说出来，
        # 免得读档的人把它当成「这批素材没价值」。不猜是哪一条原因：
        # 分支分布已经印在上面了，让读的人对着 numbers 自己对。
        print("提示：0 成功不等于没素材。W1 规则版有三处能力边界会压低成功数——"
              "IS_REACHABLE 恒为 None（不中断但给不出结论）、"
              "PLAYER_OK 只认 <video>/<audio> 标签（iframe 播放器判不出来）、"
              "存在性判定一律带 fallback_used。看上面的分支分布区分"
              "「素材质量差」和「这版规则判不了」。")
        print("另外：本批若来自 --plan，正样本还需走人工复核"
              "（review --write … → 填 verdict → review --apply）。")
    else:
        # 被拦截的**必须排除在切片之外**。它们一次搜索都没搜成，
        # 0 成功率会被读成「这个 persona 组合表现差」，而真相是
        # 「这三条压根没跑」——切片表的说服力会被这种行毁掉。
        runnable = [r for r in records if not r.search_blocked and id(r) not in scoped_pending]
        if blocked:
            print(f"以下切片只含**实际跑过**的 {len(runnable)} 个 task"
                  f"（{len(blocked)} 个被拦截的已排除）")
        by_persona: dict[str, list[int]] = {}
        for r in runnable:
            pid = str(r.provenance.get("persona_id") or "(无 provenance)")
            by_persona.setdefault(pid, []).append(1 if r.succeeded else 0)
        if len(by_persona) > 1:
            print("按 persona 切片（成功/已纳入验收）"
                  "——注意小样本别下结论：")
            for pid, vals in sorted(by_persona.items()):
                print(f"  {pid:<32} {sum(vals)}/{len(vals)}")


def _print_summary(rec, path: Path) -> None:
    if rec.search_blocked:
        print(f"  query      = {rec.query}")
        print(f"  **搜索页被反爬拦截（{rec.search_blocked}）——本次没搜成**")
        print(f"     引擎页 {rec.search_url[:70]}")
        for w in rec.warnings:
            print(f"  [warn] {w}")
        print(f"  → {path}")
        return
    s = rec.ledger.summary() if rec.ledger else {}
    # 遍历期跳过（同落地 host 上限）不是搜索期剔除——候选仍在 candidates[]
    # 里，只是没有进访。把它算进「已过滤」会让两个数对不上（18 个候选、
    # 已过滤 17），读起来像候选集被剔空了。分开打。
    skipped_host = rec.candidate_filter.get("duplicate_landing_host", 0)
    # ⚠️ **非致命降级不是「剔除了候选」**（H-32 · 2026-11-11）——
    # ``degraded_other`` 记的是「有降级但候选照取」，把它算进「已过滤」
    # 会读成「候选被剔掉了」。⚠️ **跟 ``duplicate_landing_host`` 同款**：
    # 两者的共同点是**候选仍在 ``candidates[]`` 里**。
    degraded_other = rec.candidate_filter.get(FILTER_KEY_DEGRADED_OTHER, 0)
    search_filters = {
        k: v for k, v in rec.candidate_filter.items()
        if k not in ("duplicate_landing_host", FILTER_KEY_DEGRADED_OTHER)
    }
    print(f"  query      = {rec.query}")
    print(f"  candidates = {len(rec.candidates)} (来源: {rec.candidate_source}"
          f"{'，已过滤 ' + str(sum(search_filters.values())) if search_filters else ''})")
    for c in rec.candidates[:5]:
        print(f"      #{c.rank} {c.host}  {c.text[:30]}")
    print(f"  sites      = {s.get('total_sites', 0)}  "
          f"站点级成功 = {s.get('succeeded', 0)}（**本 run 的任务级结论见上**）")
    if skipped_host:
        print(f"  跳过       = {skipped_host}（同落地 host 已达上限 "
              f"{rec.run_config.get('max_per_host')}，未遍历）")
    if degraded_other:
        print(f"  降级       = {degraded_other}（非致命降级：**候选照取**，"
              f"降级事实仍留在观察里）")
    print(f"  branches   = {json.dumps(s.get('by_branch', {}), ensure_ascii=False)}")
    missing = s.get("missing_branches") or []
    if missing:
        print(f"  未覆盖分支 = {missing}")
    for w in rec.warnings:
        print(f"  [warn] {w}")
    print(f"  → {path}")


async def cmd_check(args: argparse.Namespace) -> int:
    print("== Perceptor 能力边界 ==")
    for mode in ("rule", "llm"):
        try:
            p = build_perceptor(mode=mode)
        except Exception as exc:
            # 显式 llm 未配置后端时会抛——那是配置问题，报出来而不是崩掉整条 check
            print(f"  {mode}: 不可用 — {type(exc).__name__}: {exc}")
            continue
        ready, reason = p.health()
        print(f"  {mode}: ready={ready} — {reason}")

    rule = build_perceptor(mode="rule")
    print("\n  规则版（W1）可判的题:")
    print("    FIND_PLAY_CONTROL — 播放控件词表 + 预告片判定")
    print("    PLAYER_OK        — **判不出来就 None**（不凭标签存在性判成功，"
          "2026-10-23 · M-26）")
    print("                        <video>/<audio> 标签数与 iframe 数都**不作判据**：")
    print("                        前者会把付费墙页读成「能看正片」，"
          "后者会把导航站读成播放页（hao123 满屏 iframe）")
    print("  规则版（W1）必然 None 的题（fail-closed）:")
    for qid in (Q.SELECT_PLAY_SITES, Q.IS_REACHABLE):
        print(f"    {qid}")

    try:
        build_perceptor(mode="llm")
    except Exception:
        print("  LLM 版（W3）: 未配置后端，四题全部走语义判定")
    else:
        from trajectory_pipeline.perception.llm_perceptor import CONFIDENCE_JUDGED

        print("  LLM 版（W3）四题全走语义判定，但有三条代码层守卫不可绕过:")
        print("    采集充分性预检 — 正文与元素皆空时不问模型（实测模型会判否）")
        print("    付费墙门禁语境 — 「有播放页但要付费」不算成功（④ 代码层先判）")
        print("    ref 白名单校验 — 模型回传的 ref 必须真的在观察里")
        print(f"    置信度先验 = {CONFIDENCE_JUDGED}（未校准，**不是模型自报**）")
        print("    ⚠️ 媒体计数不作判据 — <video> 存在性不许许诺成功"
              "（2026-10-23 · M-26）")

    print(f"\n  失败分支全集（{len(questions.all_branches())} 条）: "
          f"{sorted(questions.all_branches())}")
    print(f"  不计入负样本的分支: {sorted({'unresolved', 'trailer_suspect'})}")

    print("\n== 隐私红线 ==")
    print(f"  {EXE_ENV_VAR} 未设置" if not _env_ok() else f"  {EXE_ENV_VAR} 已设置")
    print(f"  禁用的 tool（{len(FORBIDDEN_TOOLS)}）: {sorted(FORBIDDEN_TOOLS)}")

    if args.driver == "camofox":
        return await _check_camofox(
            args.probe_url,
            action_smoke=getattr(args, "action_smoke", False),
            collect_element_basis=getattr(args, "element_basis", False),
        )

    print("\n== obscura 连接 ==")
    try:
        client = McpClient.from_env()
    except RuntimeError as exc:
        print(f"  [SKIP] {exc}")
        return 0
    async with client:
        info = client.info
        print(f"  {info.name} {info.version} / 协议 {info.protocol_version} / "
              f"{info.tool_count} tools")
        drift = FORBIDDEN_TOOLS & {t["name"] for t in await client.list_tools()}
        print(f"  红线 tool 仍在服务端清单里（已在驱动层拦截）: {sorted(drift)}")
        driver = make_driver(
            client,
            kind="obscura",
            collect_element_basis=getattr(args, "element_basis", False),
        )
        await driver.goto(args.probe_url)
        obs = await driver.observe(max_chars=DEFAULT_MAX_CHARS)
        print(f"  探针页 {obs.url}: body={len(obs.body_text)}ch "
              f"source={obs.body_source} degraded={list(obs.degraded)}")
        if obs.element_basis is not None:
            _print_element_basis(obs.element_basis, obs.element_basis_error)
        elif getattr(args, "element_basis", False):
            print("  元素账目: [FAIL] 开了 --element-basis 却没采到"
                  "（见上面的 degraded）")
    return 0


def _print_element_basis(basis: Mapping[str, Any],
                         error: str | None = None) -> None:
    """打印两本账（shared / face）。

    **两本账平级打**，不合成一个数——合成就是「让两面可比」的失败版。

    ⚠️ **缺键与「空账」不是一回事**（2026-10-21）：共享口径没测到时
    存档里**缺** ``shared`` 键，而它的原因记在 ``element_basis_error`` 里。
    打印时把它显式说出来——否则「shared 缺了」会被读成「这一档是 0」。
    """
    print("  元素账目（跨面可比口径）:")
    for side in ("shared", "face"):
        block = dict(basis.get(side, {}) or {})
        if not block:
            if side == "shared" and error:
                print(f"    {side:<7} [FAIL] 没测到——{error}")
            else:
                print(f"    {side:<7} （本面给不出这一档）")
            continue
        print(f"    {side:<7} " + "  ".join(f"{k}={v}" for k, v in block.items()))
    if error:
        print(f"    ⚠️ 共享口径没测到：{error}")


async def _check_camofox(probe_url: str, *, action_smoke: bool = False,
                         collect_element_basis: bool = False) -> int:
    """``check --driver camofox``：起一次会话，打印**实测指纹**并跑一遍采集面原语。

    为什么不并进上面那段：obscura 的探针是「MCP 连得上吗 + 采得到吗」，
    camofox 这一层探的是**另两件事**——
    ①上游 REST 服务通不通 + 浏览器侧身份读数是什么（没记则批次不可归因，
      方案 §4.3）；
    ②采集面原语在真实站点上通不通（``snapshot``/``count``/``interactive``/
      ``links``），**并且**元素枚举的账目读得出来
      （P3-α：``interactive`` 的过滤丢弃是静默的，只能靠账目看）。

    ⚠️ **指纹口径与 camoufox 那支不同**（2026-10-26）：camofox 的浏览器由
    上游持有，``humanize``/``geoip``/``locale`` **由上游决定，本仓库配不了**
    ——所以这里打印的是**实测的浏览器侧读数** + ``engine`` + REST ``origin``，
    没有「请求值」那一栏。**配不了的事不写成读数**。

    失败返回 1（obscura 段不可达时返回 0）——obscura 那段不可达是「这台机器
    没配」的常态，camofox 是**本项目的执行层**，起不来就是环境坏了。
    """
    print("\n== camofox 会话 ==")
    from trajectory_pipeline.executor.browser.camofox_session import (
        CamofoxSession,
    )

    try:
        session = await CamofoxSession.launch()
    except Exception as exc:                     # noqa: BLE001
        # launch 可能抛任何东西（适配器不可执行 / REST 服务没起），
        # 这里只报类型与消息，不分类——分类等于猜。
        print(f"  [FAIL] launch 失败 — {type(exc).__name__}: {exc}")
        return 1

    async with session:
        print("  指纹（批次元数据口径；**实测的浏览器侧读数**——"
              "camofox 的 humanize/geoip/locale 由上游决定，本仓库配不了，"
              "所以没有「请求值」那一栏）:")
        for k, v in session.fingerprint.items():
            print(f"    {k:<10} = {v}")
        print("  现场读数（诊断用，不进批次元数据）:")
        for k, v in session.readings.items():
            print(f"    {k:<10} = {v}")

        driver = make_driver(kind="camofox", camofox_session=session,
                             collect_element_basis=collect_element_basis)
        try:
            await driver.goto(probe_url)
            snap = await driver.snapshot(max_chars=DEFAULT_MAX_CHARS)
            media = await driver.count("video, audio")
            iframes = await driver.count("iframe")
            elements = await driver.interactive()
        except DriverError as exc:
            print(f"  [FAIL] {exc}")
            return 1
        print(f"\n  探针页 {snap.url}")
        print(f"    title={snap.title!r} body={len(snap.body)}ch "
              f"source={snap.body_source} truncated={snap.truncated} "
              f"video/audio={media} iframe={iframes}")

        # 采集面（P3-α）：把过滤账目和元素原表都打出来。**账目要看**——
        # 「枚举出 0 个」在元素表上空着，与「这页没有可点目标」同形；
        # 账目能指出是过滤掉的还是真没有。
        stats = getattr(driver, "last_enumeration", {})
        print(f"\n  可交互元素 {len(elements)} 个（tag 列是 ARIA role）：")
        for el in elements:
            print(f"    {el.ref:<4} {el.role:<10} {el.name}")
        if stats:
            print("    过滤账目: " + "  ".join(f"{k}={v}" for k, v in stats.items()))

        # 跨面可比口径（可选）：两本账打出来，好和 obscura 面**同一段 JS**
        # 的读数直接并排比。
        if collect_element_basis:
            try:
                shared = await driver.element_basis()
            except DriverError as exc:
                # 共享口径坏了**不等于这次检查失败**——它是**测量仪器**坏了，
                # 不是页面不可信。face 账目照旧打出来（它不依赖共享口径）。
                print(f"    共享口径: [FAIL] {exc}")
                _print_element_basis({"face": dict(stats)}, str(exc))
            else:
                _print_element_basis({"shared": shared, "face": dict(stats)})

        # 采集面剩余原语（P3-β）：只报**条数**，不在这里 dump 内容——
        # 逐条核对走 `probe --driver camofox`（它把整份 Observation
        # 落盘并跑契约断言），这里只回答「接线通不通」。
        try:
            links = await driver.links()
        except DriverError as exc:
            print(f"    链接: [FAIL] {exc}")
        else:
            print(f"    链接: {len(links)} 条（前 3 条）")
            for link in links[:3]:
                print(f"      {link.text[:40]!r} → {link.href[:80]}")

        if action_smoke:
            await _camofox_action_smoke(driver, elements)
    return 0


async def _camofox_action_smoke(driver: Any, elements: Any) -> None:
    """``--action-smoke``：真填一次、真点一次，打印结果账目。

    为什么要在 CLI 里留这一条而不是只写单测：单测用的是假 page，
    它证明「我们调了哪几个 API」，**不证明那些 API 在真实页面上能跑**。
    P2 的验收判据是「动作的 camofox 调用可原样执行」——那条只能在真浏览器上量。

    ⚠️ **回车这一段在 camofox 面是「驱动缓存合并」**（A2）：上游没有独立的
    「按键」tool，回车走的是「重发同文本 + 附带回车」。所以这条冒烟**顺带
    验的就是那条合并路径**——``fill`` 之后紧跟 ``press Enter``，若缓存对不上，
    驱动会记 ``unsupported`` 而不是提交。**看到 unsupported 就是要查的信号。**

    目标一律取自**当前页的枚举结果**（不写死选择器）：要验的正是
    「枚举出来的 role+name 能被动作面定位」这条闭环。**顺序有意义**：
    先填词 + 回车（可能跳转到结果页），最后才点击（点击会离开本页）。
    """
    print("\n  动作面冒烟:")
    before = await driver.snapshot(max_chars=1)

    # ① fill + press：站内搜索的真实形态。回车带目标（压在搜索框上），
    #    不走页面级按键——后者会把「搜索框没找到」变成「在随便哪里敲回车」。
    box = next((e for e in elements if e.role in ("textbox", "searchbox")), None)
    if box is None:
        print("    [SKIP] fill/press：本页没有枚举出 textbox/searchbox")
    else:
        print(f"    fill {box.role} {box.name!r} ← '冒烟测试'")
        try:
            await driver.fill(role=box.role, name=box.name, text="冒烟测试")
            print(f"      {driver.last_action}")
            await driver.press("Enter", role=box.role, name=box.name)
            print(f"      {driver.last_action}")
        except DriverError as exc:
            print(f"    [FAIL] fill/press: {exc}")

    # ② 「不存在」那一态：页面上不可能有的名字，必须静默返回 ``not_found``
    #    而不是抛——这是假负样本防线，每次冒烟都读一遍。
    await driver.click(role="button", name="__trajectory_no_such_button__")
    print(f"    click 不存在目标 → {driver.last_action}（必须是 not_found）")

    # ③ 真点一次（放最后：点了可能导航走）。
    #
    # ⚠️ 先看页面换没换。**回车提交会导航**，而 `role+name` 是**页面级**定位：
    # 拿上一页枚举出来的名字去点新页，如果新页恰好有同名元素，会**静默点中
    # 那个不该点的元素**（不像 ref 那样必然失效报错）。所以导航后必须重新枚举。
    mid = await driver.snapshot(max_chars=1)
    if mid.url != before.url:
        elements = await driver.interactive()
        print(f"    页面已变（{mid.url[:60]}…）→ 重新枚举 {len(elements)} 个元素后再点")
    picked = next((e for e in elements if e.role in ("link", "button")), None)
    if picked is None:
        print("    [SKIP] click：本页没有枚举出 link/button")
        return
    print(f"    click {picked.role} {picked.name!r}")
    picked_url = mid.url  # 点击**前**的 URL：后面判断「跳没跳」只能拿它当基线
    try:
        await driver.click(role=picked.role, name=picked.name)
    except DriverError as exc:
        print(f"    [FAIL] click: {exc}")
        return
    print(f"      {driver.last_action}")
    after, reads, moved = await _after_action_snapshot(driver, clicked_from=picked_url)
    tail = "" if moved else "  ⚠️ URL 未变（点击没有导航，或跳转比 2s 还慢）"
    print(f"    页面: 点击前 {picked_url} → 点击后 {after.url}（读 {reads} 次）{tail}")
    empty = "  ⚠️ 2s 内没读到 title（可能是过渡态，也可能这页本来没有 <title>）" if not after.title else ""
    print(f"    标题: 点击后 {after.title!r}{empty}")


async def _after_action_snapshot(
    driver: Any, *, clicked_from: str, attempts: int = 8, delay: float = 0.25
) -> tuple[Any, int, bool]:
    """动作之后读观察：**先等 URL 真的变，再等新页读稳**，返回 ``(观察, 读了几次, 变没变)``。

    为什么不能直接 ``snapshot()`` 一次（2026-10-20 冒烟踩到，三个版本三种错法）：

    1. **读到的是整个旧页**：``click()`` 返回时不保证导航已经开始，旧页在导航前
       **天然稳定**——所以「连续两次读数一致就算稳」在这里**恒真**（那版报告
       ``URL = /s?…``，0.5s 后它其实跳到了首页）。
    2. **读到过渡态**：导航已开始但新文档还没 commit，``title`` 是空串
       （那版打出 ``标题: '百度一下，你就知道' → ''``，页面上明明有标题）。
    3. **过渡态本身也可能是稳定的**：空标题能连读两次一致——只要求「两次一致」
       仍会把过渡态交出去。所以第二阶段还要**等 title 读得出来**。

    于是两段式：①等 URL 相对动作前**变化**（导航开始的唯一硬信号）；
    ②等 ``(url, title)`` 一致**且** title 非空。

    「title 非空」只是「新文档 commit 了」的**廉价代理**，不是判据——
    真有页面没有 ``<title>``，所以预算耗尽仍返回最后一次读数（``moved`` 照实），
    由调用方打出「标题为空」的提示。**不猜、不编标题、不反复等下去。**

    这条对整条链的影响不止冒烟：动作之后立刻 ``interactive()`` 会枚举到**旧页**，
    于是下一步拿着旧页的名字去动作。
    """
    last = await driver.snapshot(max_chars=1)
    reads = 1
    moved = last.url != clicked_from
    for _ in range(attempts - 1):
        await asyncio.sleep(delay)
        cur = await driver.snapshot(max_chars=1)
        reads += 1
        if not moved:
            # 第一阶段：等导航**开始**（URL 变化）。旧页在导航前是稳定态，
            # 「两次读数一致」在这里没有意义——那正是上面第 1 条踩的坑。
            moved = cur.url != clicked_from
            last = cur
            continue
        # 第二阶段：导航已开始，还要等到 title 读得出来且连续两次一致
        if cur.title and (cur.url, cur.title) == (last.url, last.title):
            return cur, reads, True
        last = cur
    return last, reads, moved


def _env_ok() -> bool:
    import os

    return bool(os.environ.get(EXE_ENV_VAR, "").strip())


# ══════════════════════════════════════════════════════════════════════
# 取证探针（联网）
# ══════════════════════════════════════════════════════════════════════
#
# 为什么不写成一次性脚本
# ----------------------
# 存档里两边的证据互相矛盾时，**唯一能分清的是现场**。这个动作在
# 2026-10-10 一天里发生了三次（youku id_XNDE / id_XMTQ / bilibili），
# 每次都是手写一个一次性脚本——而其中一次因为「一半看存档、一半看现场」
# 判错了一笔（两个优酷 URL 强度不一致）。
#
# **混用两套取证强度是最容易犯也最难发现的错**：两笔都写进报告，
# 笔迹一样，只有回看代码才知道哪笔没开浏览器。所以这个动作必须是
# 一个**只有一个模式**的入口：要么全现场，要么都不现场。

#: 正文里出现即「**这一项与站点性质有关**」的词。刻意只列这类，
#: 不列「免费观看」——它在导航栏里的频率远高于付费提示
#: （实测优酷导航栏首词就是「续费」）。
_SITATION_MARKS = ("完整", "正片", "未删减", "无删减", "全片", "高清",
                   "会员", "开通", "续费", "立即播放", "播放")


async def _probe_one(driver: Any, url: str, *,
                     preview: int, max_chars: int | None) -> None:
    """取一次现场事实并打印。**只报事实，不下结论。**

    不下结论是关键：这个命令的用途就是给两边的争议**摆事实**，
    它一旦开始输出「所以这是付费墙」，就把取证变成了表态——
    而表态会顺着人的倾向走（当初 id_XMTQ 就是只看存档就判了付费墙，
    补了现场才发现判对了，但**那次是运气**）。

    驱动由调用方给（:func:`_probe_driver`）——**一条命令一条会话**，
    不每个 URL 重开浏览器（camofox 每次 launch 要连一次上游 REST）。
    """
    try:
        await driver.goto(url)
        obs = await driver.observe(max_chars=max_chars)
    except Exception as exc:
        print(f"  [FAIL] {type(exc).__name__}: {exc}")
        return
    finally:
        await driver.close_tab()

    body = obs.body_text or ""
    print(f"  落地 URL   : {obs.url}")
    print(f"  页面标题   : {obs.page_title}")
    print(f"  video={obs.video_tag_count}  iframe={obs.iframe_count}  "
          f"元素={len(obs.interactive_elements)}  正文={len(body)}字  "
          f"降级={list(obs.degraded)}")

    from trajectory_pipeline.perception.rule_perceptor import (
        classify_paywall, is_play_control,
    )

    pw = classify_paywall(body)
    print(f"  付费墙词表 : 「{pw or '（未命中）'}」")
    hits = [e.name for e in obs.interactive_elements if is_play_control(e.name)]
    print(f"  播放控件词表命中 {len(hits)} 个: {hits[:8]}")
    marks = [w for w in _SITATION_MARKS if w in body]
    print(f"  正文出现   : {marks}")
    if preview > 0:
        print(f"  正文前 {preview}: {body[:preview]!r}")
    # 「采集失败」与「页面真没有」在存档里同形，现场能分开：
    # 三项全空 + 有降级项 = 采集失败；元素 0 但正文长 = 页面确实这样。
    if obs.degraded and not obs.interactive_elements and not body.strip():
        print(f"  ⚠ 三项全空且有降级项 —— 这是**采集失败**，"
              f"不能据此判「页面没有播放控件」")


async def cmd_probe(args: argparse.Namespace) -> int:
    urls: list[str] = list(args.url or [])
    if args.from_archive:
        urls += _urls_of(args.from_archive, limit=args.limit)
    # 去重但**保持命令行给的顺序**：取证是一次性动作，
    # 顺序颠倒会让「先看的那笔」被后面的覆盖掉。
    urls = list(dict.fromkeys(urls))
    if not urls:
        print("没给 URL：传位置参数，或用 --from-archive 读存档里的",
              file=sys.stderr)
        return 2

    print(f"== 取证探针 · {len(urls)} 个 URL（全部走现场，"
          f"不读存档证据）==")
    kind = getattr(args, "driver", DEFAULT_KIND)
    # obscura 缺件**先查**（``RuntimeError`` 若包住整个循环，会把批内单站的
    # ``RuntimeError`` 吞成「整批失败」——分不清「没配好」与「这一站炸了」）。
    if kind == "obscura":
        try:
            McpClient.from_env()
        except RuntimeError as exc:
            print(f"  [FAIL] {exc}", file=sys.stderr)
            return 2

    async with _probe_driver(
            kind) as driver:
        print(f"  driver  = {driver.name}")
        for url in urls:
            print(f"\n── {url}")
            await _probe_one(driver, url, preview=args.preview,
                             max_chars=DEFAULT_MAX_CHARS)
    print("\n⚠ 上面是**事实**，不是结论。贴标签仍需人工裁定"
          "（review --verdicts ... --apply）")
    return 0


async def cmd_proberun(args: argparse.Namespace) -> int:
    """P1 验证工具：直接对一组 URL 跑完整 visit，**绕过搜索引擎**。

    2026-10-12 增量十三 → 阶段 1 验证工具。每 URL 走一遍完整控制流
    （IS_REACHABLE → FIND_PLAY_CONTROL → PLAYER_OK 触发 decision_branch），
    落 P1 存档，便于对照 ``decision_branch`` 对四个新分支
    （``login_required`` / ``blocked`` / ``broken`` / ``partial_free``）的真实覆盖。

    ⚠️ **生产链上不走这条路径**——W1 主链仍走 :func:`cli run` →
    ``orchestrator.run`` → 搜索引擎 → search_step.extract_candidates → visit。
    本命令仅供离线验证新分支触发条件；请勿把 ``proberun`` 的产物混入
    训练批次（它们的 ``provenance.source = "proberun"`` 是标记）。

    与 ``probe`` 不同点：``probe`` 只看 driver 现场事实、不下结论；
    ``proberun`` 走完 visit 整链（perceptor → decision_branch → record），
    落 20 活跃分支。这是「取证」与「判定」的本质区别，不要混用。
    """
    if not args.from_urls:
        print("[FAIL] --from-urls <path> 是必填（每行一个 URL）", file=sys.stderr)
        return 2
    try:
        urls = _load_url_lines(args.from_urls)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 2
    if not args.title:
        print("[FAIL] --title 是必填（visit 的目标片名，构造注入给 perceptor）",
              file=sys.stderr)
        return 2

    kind = getattr(args, "driver", DEFAULT_KIND)

    cfg = RunConfig(engine=args.engine, max_chars=args.max_chars)
    # 写进 ``output/pipeline/proberun/`` ——验证工具的产物**不**混进生产
    # 归档（``output/pipeline/*__*.json``）被训练批次 glob 收走（见
    # :class:`P1Archive` ``subdir`` 注释）。
    archive = P1Archive(Path(args.out) if args.out else None, subdir="proberun")
    perceptor = _make_perceptor(args, args.title)
    pname = getattr(perceptor, "name", "?")

    print(f"== proberun：{len(urls)} 个 URL，每 URL 一个独立 mini-run ==")
    print(f"  perceptor = {pname}")
    print(f"  task_id   = {args.task_id}")
    print(f"  title     = {args.title!r}")

    # obscura 缺件**先查**：``McpClient.from_env`` 抛 ``RuntimeError``，
    # 而那个异常若包住整个循环就会把批内单站的 ``RuntimeError`` 也吞成
    # 「整批失败」——分不清「没配好」与「这一站炸了」。缺件即报错，不猜。
    if kind == "obscura":
        try:
            McpClient.from_env()
        except RuntimeError as exc:
            print(f"[FAIL] {exc}")
            return 2

    async with _probe_driver(
            kind) as driver:
        print(f"  driver    = {driver.name}")
        from trajectory_pipeline.executor.steps.search import Candidate
        for n, url in enumerate(urls, 1):
            # 用 URL 自身作 run_id 后缀（hex 化），同 task 多 URL 不冲突
            run_id = uuid.uuid4().hex[:8]
            ledger = RunLedger(task_id=args.task_id)
            record = RunRecord(
                task_id=args.task_id,
                title=args.title,
                query="<proberun>",
                search_url="<proberun>",
                user_prompt="",
                ledger=ledger,
                perceptor=pname,
                provenance={"source": "proberun", "url": url},
                run_config=dataclasses.asdict(cfg),
                # **执行层必须记**：工具面（``{tag,label}`` vs ``{role,name}``）
                # 由它折算。不记 ⇒ 新批次会被当成 obscura-1 面渲染，
                # 而真实调用是另一种编码——「声明与真实调用对不上」，
                # 报告上看不出异常。
                driver=driver.name,
                fingerprint=dict(getattr(driver, "fingerprint", {}) or {}),
            )
            candidate = Candidate(url=url, text=url, rank=0, source_href=url)
            record.candidates = [candidate]
            record.candidate_source = "direct"

            print(f"\n[{n}/{len(urls)}] {url[:90]}")
            try:
                result = await visit_site(
                    driver, perceptor, ledger, candidate,
                    max_chars=cfg.max_chars,
                )
                record.visits.append(result)
            except Exception as exc:  # 兜底：单站炸不该毁整批
                record.warnings.append(
                    f"visit 异常: {type(exc).__name__}: {exc}"
                )

            # ── 指纹补读（2026-10-27）─────────────────────────────
            # 同 orchestrator：**构造 record 时读到的指纹必是空的**——
            # camofox 面在**第一次导航建页时**才测身份，而 record 是
            # 导航之前构造的 ⇒ 空 dict 看着像「驱动没指纹」，其实是
            # 「没记到」，且**事后补不回来**（指纹只在 launch 那一刻定）。
            # ⇒ 补读放在 visit 之后（visit 里有第一次 goto），且放在
            #    try/except **之外**——炸了也要补（炸在 goto 之后时
            #    指纹已经测到了）。
            record.fingerprint = dict(
                getattr(driver, "fingerprint", {}) or {}
            )
            record.ledger = ledger
            path = archive.write(record, task_id=args.task_id, run_id=run_id, batch_id=args.task_id)
            # 末段分支分布
            branch_count: dict[str, int] = {}
            for o in ledger.outcomes:
                key = o.branch if o.branch else "success"
                branch_count[key] = branch_count.get(key, 0) + 1
            print(f"  branches = {json.dumps(branch_count, ensure_ascii=False)}")
            print(f"  → {path}")
    return 0


async def cmd_staticprobe(args: argparse.Namespace) -> int:
    """L0 静态可达性探测（HTTP 层，无浏览器）—— 阶段 4 第一站。

    2026-10-12 增量十八配套。绕开搜索引擎与浏览器，对一组 URL 跑
    HTTP 层可达性探测（:func:`trajectory_pipeline.executor.probe.probe`），
    落 JSON 到 ``output/pipeline/staticprobe/`` 子目录（不被训练批次
    glob 收走）。

    与 :func:`cmd_proberun` 的差异：proberun 走 visit 整链（perceptor
    → decision_branch → record），下 20 活跃分支结论；staticprobe 只
    跑 HTTP 层探测，**不下分支结论**——由 ``to_branch()`` 在归档后
    单独映射（只产 ``broken`` / ``blocked`` / ``None``，与阶段 1 的
    分支口径一致——阶段 1 当时 13 活跃分支，2026-10-16 后为 20 支）。

    ⚠️ **生产链上不走这条路径**——这是离线验证工具，与 proberun
    同款，产物进 ``staticprobe/`` 子目录隔离。

    关键边界（设计文档 §6）：
    - **不复用 :mod:`executor.steps.reachability`**——后者刻意不用
      HTTP 状态码；L0 是新通道。
    - **网络层异常不归任何分支**——``unreachable_hard`` 由 reachability
      的**机器码判定**触发（``DriverUnreachableError``），留给 reachability。
    - **L0 HTTP 404/5xx 初筛只产 ``broken``**，不产 ``unreachable_hard``。
    """
    if not args.from_urls:
        print("[FAIL] --from-urls <path> 是必填（每行一个 URL）",
              file=sys.stderr)
        return 2
    try:
        urls = _load_url_lines(args.from_urls)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 2
    if not args.title:
        print("[FAIL] --title 是必填（任务名留痕 + 归档前缀；不参与探测逻辑）",
              file=sys.stderr)
        return 2

    archive = P1Archive(Path(args.out) if args.out else None,
                        subdir="staticprobe")

    print(f"== staticprobe：{len(urls)} 个 URL，HTTP 层可达性探测（无浏览器）==")
    print(f"  task_id = {args.task_id}")
    print(f"  timeout = {args.timeout}s")

    branch_count: Counter[str] = Counter()
    status_count: Counter[str] = Counter()
    leak_count = 0

    for n, url in enumerate(urls, 1):
        run_id = uuid.uuid4().hex[:8]
        print(f"\n[{n}/{len(urls)}] {url[:90]}")
        try:
            result = await probe(url, timeout_s=args.timeout)
        except Exception as exc:                              # noqa: BLE001
            # 探测函数自身已对 httpx 异常分门别类；这里兜的是「不该出
            # 现的意外」——单站炸不该毁整批。
            print(f"  [FAIL] probe 抛异常：{type(exc).__name__}: {exc}",
                  file=sys.stderr)
            continue

        branch = to_branch(result)
        branch_count[branch or "passes"] += 1
        status_count[result.landing_status] += 1

        print(f"  status_code = {result.status_code}")
        print(f"  landing     = {result.landing_status}")
        print(f"  elapsed_ms  = {result.elapsed_ms}")
        print(f"  redirects   = {result.redirect_count}")
        print(f"  branch      = {branch or '(passes to next layer)'}")
        if result.block_reason:
            print(f"  block_reason= {result.block_reason}")
        if result.error:
            print(f"  error       = {result.error}")

        path = archive.path_for(args.task_id, run_id)
        try:
            written = dump_result(result, path)
            print(f"  → {written}")
        except CredentialLeak as exc:
            leak_count += 1
            print(f"  [FAIL] {exc}", file=sys.stderr)

    print(f"\n== 汇总 ==")
    print(f"  branches = {dict(branch_count)}")
    print(f"  landing  = {dict(status_count)}")
    if leak_count:
        print(f"  ⚠️ {leak_count}/{len(urls)} 因凭据命中被拒写盘（fail-closed）")
    return 0


async def cmd_mediaprobe(args: argparse.Namespace) -> int:
    """L1 媒体解析（HTTP 拉页 + ffprobe 直连，无浏览器）—— 阶段 4 第二站。

    2026-10-13 增量二十二配套。绕开搜索引擎与浏览器，对一组 URL 跑
    HTTP 层拉页 + ffprobe 直连媒体（:func:`trajectory_pipeline.executor.probe.probe_media`），
    落 JSON 到 ``output/pipeline/mediaprobe/`` 子目录（不被训练批次
    glob 收走），与 L0 ``staticprobe`` 同款。

    与 :func:`cmd_staticprobe` 的差异：L0 只跑 HTTP GET 探测可访问性；
    L1 在来源页 200 后再走 ``HTML 解析 media/iframe`` + ``iframe 1 跳`` +
    ``ffprobe 直连每条 media``，**下分支结论**（由 ``to_media_branch()``
    映射：``broken`` / ``partial_free`` / ``None``）。

    ⚠️ **生产链上不走这条路径**——这是离线验证工具，与 ``proberun`` 同款，
    产物进 ``mediaprobe/`` 子目录隔离。

    关键边界（设计文档 §6 / 增量二十二）：

    - **ffprobe 未装 → fail-closed**——与 ``OBSCURA_EXE`` 同款纪律：缺即报错，
      不拿「子进程不可用」猜「媒体不存在」。
    - **iframe 1 跳解析**——``MAX_IFRAME_HOPS = 1``，超过即停。
    - **凭据闸门复用 :func:`scan_credentials`**——iframe 拉回的 HTML / media URL
      可能含 cookie / token，**不能绕过**（与 L0 同款）。
    - **L1 与 L0 不重叠**——L0 在 HTTP 层已报 ``broken`` / ``blocked``；到 L1 时
      来源页已经 200，L1 只产 ``broken``（媒体坏）与 ``partial_free``（试看）。
    """
    if not args.from_urls:
        print("[FAIL] --from-urls <path> 是必填（每行一个 URL）",
              file=sys.stderr)
        return 2
    try:
        urls = _load_url_lines(args.from_urls)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 2
    if not args.title:
        print("[FAIL] --title 是必填（任务名留痕 + 归档前缀；不参与探测逻辑）",
              file=sys.stderr)
        return 2

    if not ffprobe_available(bin_name=FFPROBE_BIN):
        print(
            f"[FAIL] ffprobe 未在本机 PATH 中找到（bin_name={FFPROBE_BIN}）。"
            f"L1 媒体解析需要 ffprobe；安装并重试。"
            f"也可换用别的二进制名（需改源码默认）——本 CLI 与 ``OBSCURA_EXE`` "
            f"同款纪律：缺件即报错，不猜。",
            file=sys.stderr,
        )
        return 3

    archive = P1Archive(Path(args.out) if args.out else None,
                        subdir="mediaprobe")

    print(f"== mediaprobe：{len(urls)} 个 URL，HTTP 拉页 + ffprobe 直连（无浏览器）==")
    print(f"  task_id = {args.task_id}")
    print(f"  timeout = {args.timeout}s")
    print(f"  ffprobe = {FFPROBE_BIN} (PARTIAL_FREE_MAX_DURATION_S={PARTIAL_FREE_MAX_DURATION_S})")

    branch_count: Counter[str] = Counter()
    media_count_total = 0
    leak_count = 0

    for n, url in enumerate(urls, 1):
        run_id = uuid.uuid4().hex[:8]
        print(f"\n[{n}/{len(urls)}] {url[:90]}")
        try:
            result = await probe_media(
                url, timeout_s=args.timeout,
                runner=run_ffprobe_subprocess,
            )
        except Exception as exc:                              # noqa: BLE001
            # 探测函数自身已对 httpx / ffprobe 异常分门别类；
            # 这里兜的是「不该出现的意外」——单站炸不该毁整批。
            print(f"  [FAIL] probe 抛异常：{type(exc).__name__}: {exc}",
                  file=sys.stderr)
            continue

        branch = to_media_branch(result)
        branch_count[branch or "passes"] += 1
        media_count_total += len(result.media_urls)

        print(f"  media_urls    = {len(result.media_urls)}")
        print(f"  iframe_urls   = {len(result.iframe_urls)}")
        print(f"  probed        = {len(result.probed)} "
              f"(ok={sum(1 for p in result.probed if p.ok)})")
        print(f"  elapsed_ms    = {result.elapsed_ms}")
        print(f"  branch        = {branch or '(passes to next layer)'}")
        if result.probed:
            short = [p for p in result.probed if p.ok and p.duration_s <= PARTIAL_FREE_MAX_DURATION_S]
            if short:
                print(f"  short_media   = {len(short)} (≤{PARTIAL_FREE_MAX_DURATION_S}s)")
            broken = [p for p in result.probed if not p.ok]
            if broken:
                print(f"  failed_probed = {len(broken)} (ffprobe failed)")

        path = archive.path_for(args.task_id, run_id)
        try:
            written = dump_media_result(result, path)
            print(f"  → {written}")
        except CredentialLeak as exc:
            leak_count += 1
            print(f"  [FAIL] {exc}", file=sys.stderr)

    print(f"\n== 汇总 ==")
    print(f"  branches = {dict(branch_count)}")
    print(f"  media_url_total = {media_count_total}")
    if leak_count:
        print(f"  ⚠️ {leak_count}/{len(urls)} 因凭据命中被拒写盘（fail-closed）")
    return 0





# cmd_mediabrowse 函数本体（带前后各 2 空行）—— 供 inserter 拼接。
# 中文以 UTF-8 落盘；中文 / emoji 不会破坏这里因为我们走 Path.write_text。
async def cmd_mediabrowse(args: argparse.Namespace) -> int:
    """L2 浏览器媒体探针（JS-aware，依赖 PageDriver 协议）—— 阶段 4 第三站。

    2026-10-13 增量二十三配套。绕开搜索引擎；在 PageDriver 协议上跑
    probe_browser_media 拿 <video> / <audio> 真实 playback 状态
    （currentTime / readyState / videoWidth / error code 等），
    落 JSON 到 output/pipeline/mediabrowse/ 子目录（不被训练批次
    glob 收走）。

    与 cmd_mediaprobe 的差异：L1 在 HTTP 层 + ffprobe 直连媒体文件，
    **拿不到真实 playback 时序**——它只能看 mp4 头部 & metadata；
    L2 用浏览器 JS 拿两次 currentTime 采样比对，确认是否真推进、
    readyState / videoWidth 是否正常、media error.code 是什么。
    partial_free 的判定在 L2 这层才算完整（DOM 真实状态）。

    关键边界（设计文档 §6 / 增量二十三）：
    - **依赖 PageDriver 协议**——不直连 obscura，留协议层替换余地。
    - **默认 fake driver**——CLI 不打开真浏览器，只验契约与
      to_branch 映射；KPI 验证 partial_free 形态必须接 obscura
      （L2 与 L0/L1 的本质区别：没真浏览器时 L2 只能探 mock）。
    - **凭据闸门复用 scan_credentials**——同 L1。
    - **L2 与 L0/L1 不重叠**——L2 只能新增「JS-aware 黑屏」与
      「试看形态二次确认」。L0 已判 broken/blocked；L1 已判媒体坏。
    """
    if not args.from_urls:
        print("[FAIL] --from-urls <path> 是必填（每行一个 URL）",
              file=sys.stderr)
        return 2
    if not args.title:
        print("[FAIL] --title 是必填（任务名留痕 + 归档前缀；不参与探测逻辑）",
              file=sys.stderr)
        return 2

    driver_choice = getattr(args, "driver", "fake")
    if driver_choice == "fake":
        return await _mediabrowse_with_driver(args, FakePageDriver())
    if driver_choice == "obscura":
        # 真实驱动：复用一条 MCP 连接跑整批
        # （ObscuraDriver docstring 要求：多站遍历应复用连接 + tab 切换，
        # 不是每步重连——避免 50MB V8 isolate × N 的浪费）
        try:
            client = McpClient.from_env()
        except RuntimeError as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 3
        try:
            async with client:
                driver_obj = make_driver(client, kind="obscura")
                return await _mediabrowse_with_driver(args, driver_obj)
        except McpError as exc:
            print(f"[FAIL] obscura MCP 连接失败: {exc}", file=sys.stderr)
            return 3
    if driver_choice == "camofox":
        # **生产面**（2026-10-26 owner 裁定后）。L2 要在**真实生产面**上
        # 采两次 ``currentTime`` 判「真推进」——探针跑的浏览器不是生产面，
        # 结论就不能外推（与「工具声明按面取」同一条纪律）。
        try:
            async with _probe_driver("camofox") as driver_obj:
                return await _mediabrowse_with_driver(args, driver_obj)
        except RuntimeError as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 3
    print(
        f"[FAIL] --driver 取值 {driver_choice!r} 不在 "
        f"('fake', 'obscura', 'camofox') 内",
        file=sys.stderr,
    )
    return 2


_BODY_INNER_TEXT_JS: str = "document.body.innerText"
_BODY_EXCERPT_MAX_CHARS: int = 1200
_SNAPSHOT_EXCERPT_MAX_CHARS: int = 600


async def _collect_l4_text(
    driver: PageDriver,
    *,
    timeout_s: float,
) -> tuple[str, str]:
    """L4 文本采集——鸭子调用 driver.evaluate(innerText) / driver.snapshot()。

    Returns:
        (body_excerpt, snapshot_excerpt) 元组。任何一项失败 → 空字符串。
        不抛异常——L4 文本降级不能毁整批（L5 仲裁走 MediaSignal 兜底）。

    关键边界：
    - 真实 ObscuraDriver.snapshot() 返 CleanedSnapshot（带 title / body），
      fake 通过同名方法返字符串。鸭子兼容靠 str() 化即可。
    - body_excerpt 取 innerText 前 1200 字符——长文 / 列表页会截断但
      不影响关键词命中（前几句总是最权威的页面引文）。
    """
    body_excerpt = ""
    snapshot_excerpt = ""
    try:
        raw = await asyncio.wait_for(
            driver.evaluate(_BODY_INNER_TEXT_JS), timeout=timeout_s
        )
        if isinstance(raw, str):
            body_excerpt = raw[:_BODY_EXCERPT_MAX_CHARS]
    except (asyncio.TimeoutError, DriverError, Exception):  # noqa: BLE001
        pass

    try:
        snap = await asyncio.wait_for(
            driver.snapshot(max_chars=_SNAPSHOT_EXCERPT_MAX_CHARS),
            timeout=timeout_s,
        )
        snapshot_excerpt = str(snap)[:_SNAPSHOT_EXCERPT_MAX_CHARS]
    except (asyncio.TimeoutError, DriverError, Exception):  # noqa: BLE001
        pass

    return body_excerpt, snapshot_excerpt


async def _run_l4_review_async(
    driver: PageDriver,
    result: BrowserProbeResult,
    page_quotes: tuple[str, ...] = (),
    *,
    timeout_s: float = 8.0,
    reviewer: VLMReviewer | None = None,
    reviewer_name: str = "heuristic",
) -> tuple[VLMReviewResult, str, str]:
    """L4 VLM 复核 async 入口（cli 主循环直接 await）。

    Returns:
        ``(VLMReviewResult, body_excerpt, snapshot_excerpt)`` 三元组。
        主循环用 ``body_excerpt / snapshot_excerpt`` 写回 ``BrowserProbeResult``，
        让 dump JSON 落盘时能看到 L4 实际消费的页面正文（记 3）。

        失败 sentinel: ``note="vlm_error"``, ``label="unknown"``,
        ``paywall_type="none"``, ``confidence=0.0``，附空字符串 body/snapshot。

    .. note::
        增量三十四（2026-10-13）：``reviewer_name`` 关键字参数引入，
        默认 ``"heuristic"``，与历史行为完全一致；显式 ``"multim"``
        时走 :class:`MultimVLMReviewer`（无 key 自动降级到启发式）。
        ``reviewer`` 形参保留——测试 / 上层可直接注入 mock。
    """
    if reviewer is None:
        reviewer = build_reviewer(reviewer_name)

    body = ""
    snapshot = ""
    try:
        body, snapshot = await _collect_l4_text(driver, timeout_s=timeout_s)
    except Exception as exc:  # noqa: BLE001
        return _vlm_error_sentinel(
            f"text collect fail: {type(exc).__name__}: {exc}"
        ), body, snapshot

    inp = VLMReviewInput(
        signal=result.signal,
        body_excerpt=body,
        snapshot_excerpt=snapshot,
        page_quotes=page_quotes,
        final_url=result.final_url,
    )
    try:
        return reviewer.review(inp), body, snapshot
    except Exception as exc:  # noqa: BLE001
        return _vlm_error_sentinel(
            f"reviewer fail: {type(exc).__name__}: {exc}"
        ), body, snapshot


def _vlm_error_sentinel(reason: str) -> VLMReviewResult:
    """L4 reviewer 失败时的 sentinel result——fail-soft 不外抛。

    L5 仲裁看到 note="vlm_error" + confidence=0.0 时降权（与 L3 rule
    命中冲突时不强行仲裁），让人工复核队列兜底。
    """
    return VLMReviewResult(
        label="unknown",
        paywall_type="none",
        evidence=f"VLM 复核失败: {reason[:120]}",
        confidence=0.0,
        note="vlm_error",
        source="heuristic",
    )


async def _mediabrowse_with_driver(args: argparse.Namespace,
                                   driver_obj: PageDriver) -> int:
    """L2 mediabrowse 主循环（driver 生命周期由 cmd_mediabrowse 负责）。

    cmd_mediabrowse 拆分后：driver 选择 + 连接管理在顶层，主循环放这里。
    fake / obscura 两条路径都走同一份循环（探针 + 凭据闸门 + 落盘）。

    2026-10-13 增量二十五：每 URL probe 之后串 :func:`_run_l4_review`
    把 VLMReviewResult 写到 ``result.vlm_review`` 字段；文本源由
    :func:`_collect_l4_text` 鸭子采集，driver 不支持 .snapshot() /
    .evaluate(innerText) 时降级为空字符串。
    """
    try:
        urls = _load_url_lines(args.from_urls)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 2

    archive = P1Archive(_archive_root(args), subdir="mediabrowse")

    print(f"== mediabrowse：{len(urls)} 个 URL，L2 JS-aware 浏览器探针 ==")
    print(f"  task_id = {args.task_id}")
    print(f"  timeout = {args.timeout}s")
    print(f"  wait    = {args.wait_s}s (PROBE_WAIT_S={PROBE_WAIT_S})")
    print(f"  driver  = {driver_obj.name} (PARTIAL_FREE_MAX_CURRENT_TIME_S="
          f"{PARTIAL_FREE_MAX_CURRENT_TIME_S})")

    branch_count = Counter()
    leak_count = 0

    for n, url in enumerate(urls, 1):
        run_id = uuid.uuid4().hex[:8]
        print(f"\n[{n}/{len(urls)}] {url[:90]}")
        try:
            result = await probe_browser_media(
                driver_obj, url,
                timeout_s=args.timeout,
                wait_s=args.wait_s,
            )
        except Exception as exc:                              # noqa: BLE001
            # 探测函数自身已对 asyncio / driver 异常分门别类；
            # 这里兜的是「不该出现的意外」——单站炸不该毁整批。
            print(f"  [FAIL] probe 抛异常：{type(exc).__name__}: {exc}",
                  file=sys.stderr)
            continue

        branch = to_browser_branch(result)
        branch_count[branch or "passes"] += 1

        # 增量二十八：L1 ffprobe 真接入——L2 之后、L4 之前注入。
        # 与 L4 / L5 同款 fail-soft：异常不毁整批；credential / driver 短路跳过。
        # L1 不封装浏览器，只跑 HTTP GET 来源页 + ffprobe 子进程。
        # 触发条件：--no-l1 关闭 / ffprobe_available() 失败 / fail-closed → 跳过。
        l1_probe_result = None
        if getattr(args, "no_l1", False):
            # 用户显式关 L1——保持 l1_probe=None。
            pass
        elif result.note in ("credential_leak", "driver_missing", "timeout", "driver_error"):
            # fail-closed 路径：L2 已经短路，凭据闸门语义不再污染。
            pass
        elif not ffprobe_available():
            # 缺 ffprobe 二进制——降级跳过，不阻塞主链。
            pass
        else:
            try:
                _l1_timeout = float(getattr(args, "l1_timeout", 10.0))
                l1_probe_result = await probe_media(
                    url, timeout_s=_l1_timeout,
                    runner=run_ffprobe_subprocess,
                )
                _l1_branch = to_media_branch(l1_probe_result)
                print(f"  l1_branch      = {_l1_branch or '(passes to next layer)'}")
                print(f"  l1_media_urls  = {len(l1_probe_result.media_urls)}")
                print(f"  l1_probed_ok   = {sum(1 for p in l1_probe_result.probed if p.ok)}"
                      f"/{len(l1_probe_result.probed)}")
                print(f"  l1_elapsed_ms  = {l1_probe_result.elapsed_ms}")
            except Exception as exc:  # noqa: BLE001
                print(f"  [FAIL] L1 ffprobe 异常：{type(exc).__name__}: {exc}",
                      file=sys.stderr)
                l1_probe_result = None
        result = dataclasses.replace(result, l1_probe=l1_probe_result)

        # 增量二十五：L4 VLM 复核（每 URL probe 完成后跑）—— fail-soft，
        # 不让 reviewer 错误毁整批；vlm_review 失败时返 sentinel（note=vlm_error）
        # 让 dump 仍能写盘，仲裁层看到 note="vlm_error" 降权处理。
        # 注意：credential_leak / driver_missing / timeout / driver_error
        # 这些 fail-closed result 没真实 DOM——不跑 L4（避免污染凭据闸门
        # fail-closed 语义：test_credential_url_blocks_before_driver 守的就是这点）。
        if result.note in ("credential_leak", "driver_missing", "timeout", "driver_error"):
            # fail-closed 路径：不调 driver，不污染凭据闸门 fail-closed 语义。
            vlm_review = _vlm_error_sentinel(f"skipped: probe note={result.note}")
            l4_body = ""
            l4_snapshot = ""
        else:
            try:
                vlm_review, l4_body, l4_snapshot = await _run_l4_review_async(
                    driver_obj, result,
                    page_quotes=(),
                    timeout_s=getattr(args, "l4_timeout", 8.0),
                    reviewer_name=getattr(args, "reviewer", "heuristic"),
                )
            except Exception as exc:  # noqa: BLE001
                # _run_l4_review_async 自身不抛——这里兜 async 协议外的死循环 / OOM。
                print(f"  [FAIL] L4 复核抛异常：{type(exc).__name__}: {exc}",
                      file=sys.stderr)
                vlm_review = _vlm_error_sentinel(
                    f"outer try: {type(exc).__name__}: {exc}"
                )
                l4_body = ""
                l4_snapshot = ""
        # frozen dataclass 不可变 → dataclasses.replace 出新实例。
        # 增量二十五：L4 采集的 body/snapshot 文本也一并写回 result——
        # 让 dump JSON 落盘时能看到 L4 实际消费的页面正文（记 1）。
        result = dataclasses.replace(
            result,
            vlm_review=vlm_review,
            body_excerpt=l4_body,
            snapshot_excerpt=l4_snapshot,
        )

        # 增量二十六：L3 规则层独立判定（在 L4 之后、L5 之前；触发条件同 L4 fail-closed）。
        # L3 不调 LLM，直接对 body_text 做全文关键词扫描，产出 access_kind / paywall_type。
        # L5 仲裁层会消费 result.l3_decision + result.vlm_review 做一致/冲突判定。
        l3_decision = None
        if result.note in ("credential_leak", "driver_missing", "timeout", "driver_error"):
            # fail-closed：没有真实 DOM，L3 无依据可读。
            l3_decision = None
        else:
            try:
                _l3_obs = Observation(
                    url=result.final_url or result.requested_url,
                    page_title="",
                    body_text=l4_body,  # L4 已采集的 body；snapshot 不参与 L3
                )
                _l3 = RulePerceptor()
                l3_decision = _l3.decide_business_signal(_l3_obs)
                # 如果 L3 识别到 paywall，再问 paywall_type 子问题（细粒度定档）。
                if l3_decision.payload.get("access_kind") == "paywall":
                    l3_paywall_dec = _l3.decide_paywall_type(_l3_obs)
                    # paywall_type 合并到 payload；保留 business.signal 的 kind/confidence。
                    merged_payload = dict(l3_decision.payload)
                    merged_payload.update(l3_paywall_dec.payload)
                    l3_decision = dataclasses.replace(
                        l3_decision,
                        payload=MappingProxyType(merged_payload),
                    )
            except Exception as exc:  # noqa: BLE001
                # L3 同步扫描，不应抛错；任何异常都降级为 None（fail-closed 同 L4）。
                print(f"  [FAIL] L3 规则层异常：{type(exc).__name__}: {exc}",
                      file=sys.stderr)
                l3_decision = None
        result = dataclasses.replace(result, l3_decision=l3_decision)

        # 增量二十万：L5 仲裁层注入\uff08L3 之后001L5 仲裁层输出 SiteOutcome\uff09。
        l5_outcome = None
        try:
            l5_outcome = arbitrate_l5(result)
        except Exception as exc:  # noqa: BLE001
            # L5 应在 L3 有输出时仍能运行\uff0c仅作最后 catch\uff1bfail-closed \u2192 None
            print(f"  [FAIL] L5 仲裁层异常：{type(exc).__name__}: {exc}", file=sys.stderr)
            l5_outcome = None
        result = dataclasses.replace(result, l5_outcome=l5_outcome)

        sig = result.signal
        print(f"  driver        = {result.driver_name}")
        print(f"  media_count   = {result.media_count}")
        print(f"  play_started  = {sig.play_started}")
        print(f"  progress      = {sig.timeupdate_progress} "
              f"(current_time={sig.current_time_sec}s)")
        print(f"  frames_decoded= {sig.frames_decoded}")
        print(f"  black_screen  = {sig.black_screen}")
        print(f"  media_error   = {sig.media_error}")
        print(f"  elapsed_ms    = {result.elapsed_ms}")
        print(f"  branch        = {branch or '(passes to next layer)'}")
        if result.note:
            print(f"  note          = {result.note}")
        if result.error:
            print(f"  error         = {result.error}")

        # 增量二十五：L4 VLM 复核结果打印——3 行主体。
        rv = vlm_review
        print(f"  vlm_label     = {rv.label}")
        print(f"  vlm_paywall   = {rv.paywall_type}")
        print(f"  vlm_confidence= {rv.confidence}")
        if rv.price is not None:
            print(f"  vlm_price     = {rv.price} {rv.currency or ''}")
        if rv.note:
            print(f"  vlm_note      = {rv.note}")
        # evidence 单独打一行（避免与其他字段同行太长）
        print(f"  vlm_evidence  = {rv.evidence[:80]}")

        # 增量二十六：L3 规则层判定结果 4 行打印
        l3d = result.l3_decision
        if l3d is None:
            print("  l3_kind       = (skipped)")
            print("  l3_paywall_type = (n/a)")
        else:
            l3p = l3d.payload
            l3_kind = l3p.get('access_kind', '(unknown)')
            l3_ptype = l3p.get('paywall_type', '(none)')
            l3_hit = l3p.get("hit_keyword", "") or ""
            print(f"  l3_kind       = {l3_kind}")
            print(f"  l3_paywall_type = {l3_ptype}")
            print(f"  l3_confidence = {l3d.confidence}")
            print(f"  l3_hit        = {l3_hit[:60]!r}")

        path = archive.path_for(args.task_id, run_id)
        try:
            written = dump_browser_result(result, path)
            print(f"  → {written}")
        except CredentialLeak as exc:
            leak_count += 1
            print(f"  [FAIL] {exc}", file=sys.stderr)
            continue
        # 增量三十六：L6 人工触发器——mediabrowse 路径末尾自动派发。
        # 判据与 run 路径同源：REVIEW_BRANCHES（unresolved /
        # trailer_suspect / player_unverified）+ AUTO_REVIEW_NOTES
        # （vlm_error / credential_leak / timeout / driver_missing /
        # driver_error）双轨触发；详见 review_queue.extract_from_browser_result。
        _dispatch_l6_summary(result, args.task_id, root=_archive_root(args))

    print(f"\n== 汇总 ==")
    print(f"  branches = {dict(branch_count)}")
    if leak_count:
        print(f"  ⚠️ {leak_count}/{len(urls)} 因凭据命中被拒写盘（fail-closed）")
    return 0


class FakePageDriver:
    """L2 mediabrowse 默认 in-process mock PageDriver。

    2026-10-13 增量二十三配套。L2 :func:`probe_browser_media` 只需 3 个原语：
    ``name`` / ``goto`` / ``evaluate``。``evaluate`` 返回 ``{"count": 0, "media": []}``
    → :func:`_parse_media_payload` 出空 :class:`MediaSignal` → ``media_count=0``
    → :func:`to_browser_branch` 返 ``None``（passes）。

    设计动机：CLI 默认不开真浏览器——KPI 验证 partial_free 形态必须接
    obscura driver 才能跑（这是 L2 与 L0/L1 的本质区别：**没真浏览器时
    L2 只能探 mock，无法验 partial_free**）。

    关键边界：
    - **仅实现 L2 探针用到的 3 原语**——其他原子原语（snapshot / links /
      interactive / click 等）靠鸭子类型按需调用，L2 探针不触达。
    - **不抛异常**——与真 obscura 协议的「失败抛 DriverError」不同，
      fake 默认走 happy path；要测错误分支请走单测。
    """

    name: str = "fake"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        # 增量二十五：L4 文本输入预设（test 驱动 fake body/snapshot 文本）。
        self._fake_body_text: str = ""
        self._fake_snapshot_text: str = ""

    def set_body_text(self, text: str) -> None:
        """预设置 fake body innerText（让 :meth:`evaluate` 命中时返文本）。"""
        self._fake_body_text = text

    def set_snapshot_text(self, text: str) -> None:
        """预设置 fake snapshot 文本（同上）。"""
        self._fake_snapshot_text = text

    async def goto(self, url: str, *, wait_until: str = "load") -> None:
        self.calls.append(("goto", url))

    async def evaluate(self, expression: str) -> Mapping[str, Any]:
        # L4 文本采集：识别 `document.body.innerText` → 返回字符串。
        # 注意：协议返回类型实际是 ``Any``——L4 文本采集需要返回
        # 字符串，鸭子类型兼容 obscura 真实驱动（同样返字符串）。
        if expression.strip().startswith("document.body.innerText"):
            self.calls.append(("evaluate:body", expression[:32]))
            return self._fake_body_text

        # L2 探针只看 ``{count, media: [...]}`` 形态；返回空集让 ``to_branch``
        # 走 ``None``（passes），验证 fake driver 的 happy-path 契约。
        self.calls.append(("evaluate", expression[:32]))
        return {"count": 0, "media": []}

    async def snapshot(
        self, *, max_chars: int | None = None, degraded: list[str] | None = None
    ) -> str:
        # L4 文本采集：snapshot 返字符串（同 evaluate("document.body.innerText")）。
        # 真实 ObscuraDriver.snapshot() 返 CleanedSnapshot（带 title / body）；
        # fake 简化——只预设 body / snapshot 文本。
        self.calls.append(("snapshot", str(max_chars)))
        if degraded is not None:
            degraded.append("fake_snapshot")
        return self._fake_snapshot_text or self._fake_body_text

    async def close(self) -> None:
        self.calls.clear()


def _load_url_lines(path: str) -> list[str]:
    """读 URL 文件——每行一条；``#`` 开头视为注释。

    失败的姿势：空文件抛 :class:`ValueError`，文件缺失抛
    :class:`FileNotFoundError`——两者都让 ``cmd_proberun`` 显式 fail
    不要「静默通过、跑 0 条」。空跑 0 条时终端上「proberun 完成」与
    「proberun 没东西可跑」长得一模一样，而后者经常是 URL 文件路径
    拼错的产物。
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"--from-urls 文件 {p} 不存在")
    out: list[str] = []
    for raw in p.read_text(encoding="utf-8").splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        out.append(s)
    if not out:
        raise ValueError(f"--from-urls 文件 {p} 无 URL（除 # 注释外）")
    return out


#: L6 自动派发的末尾打印格式。**只一行汇总**，不逐条打印（生产链
#: 长跑时逐条 = 刷屏）。失败原因写在 ``dispatch_l6`` 内部，已经
#: fail-soft 返回 ``written=0, skipped=0``——这种情况不打空行，避免
#: 误读成「派发成功 0 条」。
_L6_SUMMARY: Final = "  L6 dispatch: +{written} 条（去重跳过 {skipped}）"


def _dispatch_l6_summary(
    item: Any,
    task_id: str,
    root: Path | str | None = None,
) -> None:
    """把 :func:`review_queue.dispatch_l6` 包装成「一行打印 + 异常吞掉」。

    L6 派发是**派发管线**而不是**生产管线**：派发失败不该让整条 CLI
    崩掉（落 P1 已写完，那才是核心资产）。失败在控制台冒一行提示就
    够了——与 ``check-archives`` 的「**跳过**必须看得见」同源纪律，
    跳过 N 条总比「静默吞掉」强。
    """
    try:
        written, skipped = dispatch_l6(
            item, task_id=task_id, queue_path=auto_queue_path(root),
        )
    except Exception as exc:                              # noqa: BLE001
        print(f"  L6 dispatch fail: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return
    if written or skipped:
        print(_L6_SUMMARY.format(written=written, skipped=skipped))


def _urls_of(archive: str, *, limit: int | None) -> list[str]:
    """从 P1 存档里取待复核的 URL。

    存在的意义是**不用手打 URL**：当初那个一次性脚本把 3 个 URL
    硬编码在源码里，抄错一个字符就探到别的页面，而报告上完全看不出来。
    """
    try:
        items = collect_reviews(Path(archive))
    except Exception as exc:
        print(f"  [SKIP] 读 {archive} 失败：{type(exc).__name__}: {exc}",
              file=sys.stderr)
        return []
    urls = [i.landed_url or i.url for i in items if (i.landed_url or i.url)]
    return urls[:limit] if limit else urls


# ══════════════════════════════════════════════════════════════════════
# 模块 1：采样（不联网）
# ══════════════════════════════════════════════════════════════════════


def cmd_gen(args: argparse.Namespace) -> int:
    """采样任务实例并落一份「执行计划」。

    产出单独落盘的必要性：计划里带全量 provenance（persona 维度、
    检索模式、兼容性、归一结论），这些字段要在**跑完之后**用于切片出分。
    不落盘就等于让人在跑完后重新回忆"当时喂的是哪个人设"。
    """
    from trajectory_pipeline.taskgen.persona.library import (
        DEFAULT_LIBRARY_PATH,
        load_library,
    )
    from trajectory_pipeline.taskgen.sampler import sample_tasks
    from trajectory_pipeline.taskgen.skeleton import load_skeletons

    library = load_library(args.library)
    skeletons = load_skeletons(args.tasks)
    batch = sample_tasks(
        args.n, library=library, skeletons=skeletons,
        seed=args.seed, strata=tuple(args.strata or ("genre", "popularity", "persona_presence")),
        w1_only=not args.all_modes,
    )

    print(f"画像库 {library.source}（{len(library)} 条, digest={library.digest()}）")
    print(f"骨架   {len(skeletons)} 条")
    r = batch.report
    print(f"\n产出 {r.produced}/{r.requested} 条"
          f"（归一过 {r.normalize_accepted} / 退回 {r.normalize_rejected}）")
    print(f"  骨架使用 {len(r.skeleton_usage)} 个 | 人设使用 {len(r.persona_usage)} 个")
    print(f"  模式分布 {r.by_mode}")
    if r.excluded_by_skeleton_mode:
        print(f"  骨架库 W1 可跑 {r.skeletons_w1_runnable}/{r.skeletons_seen}"
              f"（排除 {sum(r.excluded_by_skeleton_mode.values())} 个："
              f"{r.excluded_by_skeleton_mode}）")
    for w in r.warnings():
        print(f"  [warn] {w}")

    if args.show:
        for inst in batch.instances[:args.show]:
            print(f"\n  [{inst.task_id} | {inst.persona_id} | "
                  f"spec={inst.provenance.get('actual_specificity')} | "
                  f"tier={inst.provenance.get('content_tier')}]")
            print(f"    表述：{inst.prompt_text}")
            print(f"    检索：{inst.search_query}")

    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(batch.to_json(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"\n→ {out}")
    return 0


def cmd_check_persona(args: argparse.Namespace) -> int:
    """画像库覆盖度 + 判分保真探针体检。

    两个体检**分开报**，因为它们回答不同的问题：
    前者答"切片轴撑不撑得起结论"，后者答"渲染有没有丢判分要求"。
    合成一个数字的话，「探针 100% 通过」会被读成「画像库健康」——
    而前者可能正是因为太宽而恒过。
    """
    from trajectory_pipeline.taskgen.persona.library import load_library
    from trajectory_pipeline.taskgen.sampler import probe_skeletons
    from trajectory_pipeline.taskgen.skeleton import load_skeletons, mode_distribution

    library = load_library(args.library)
    skeletons = load_skeletons(args.tasks)

    print("== 骨架 ==")
    print(f"  {len(skeletons)} 条，模式分布 {mode_distribution(skeletons)}")
    print(f"  W1 可跑 {sum(1 for s in skeletons if s.runnable_in_w1)} 条")

    print("\n== 画像库覆盖度 ==")
    print(f"  {len(library)} 条，digest={library.digest()}")
    for dim, counts in library.coverage().items():
        present = {k: v for k, v in counts.items() if v}
        low = [k for k, v in present.items() if v <= 2]
        flag = f"  ⚠️ 仅 {low} 各 ≤2 条（切片表会出单格行）" if low else ""
        print(f"  {dim:20s} {present}{flag}")
    missing = library.missing_dims()
    degenerate = library.degenerate_dims()
    if missing:
        print(f"\n  [FAIL] 从未覆盖的取值：{missing}")
    if degenerate:
        print(f"  [WARN] 只落在 ≤2 档的维度：{degenerate}")
    if not missing and not degenerate:
        print("\n  覆盖度健康：无缺档、无退化维度")

    print("\n== 判分保真探针 ==")
    rep = probe_skeletons(library, skeletons, limit=args.probe_limit)
    print(f"  接受率 {rep['accept_rate']}（{rep['accepted']}/{rep['total']}）")
    if rep["by_constraint"]:
        print(f"  丢失分布：{rep['by_constraint']}")
        print("  ⚠️ 先判断是渲染器有 bug 还是探针过严，**不要直接调宽探针**")
    else:
        print("  无丢失")
    for row in rep["samples"][:3]:
        print(f"    {row['task_id']} {row['fail_kind']}: {row['reason']}")
        print(f"      渲染→{row['text'][:70]}")
        print(f"      原文→{row['origin'][:70]}")

    _print_dimension_spread(rep.get("dimension_spread") or {})
    return 1 if missing else 0


def _print_dimension_spread(spread: Mapping[str, Any]) -> None:
    """报「**实际落地**的维度分布」——与上面的「库覆盖度」不是一回事。

    覆盖度答「库里有没有这一档」，这里答「这批样本真正落到了几档」。
    两者会在降级维度上分叉：库里 ``task_specificity`` 三档齐全，
    而渲染后可能全是指名。**只有后者能预警切片表里那一维会退化成单行。**

    单开一节而不是并进覆盖度：合成一个数字的话，「探针 100% 通过」
    会被读成「画像库健康」——那两件事回答的根本不是同一个问题。
    """
    if not spread:
        return
    print("\n== 实际落地的维度分布（切片分母看这一节）==")
    # 两种退化**成因不同、处置也不同**，必须分开报：
    #   结构性 —— 渲染器在 W1 下表达不出这一维，补画像库也没用，只能等 W3；
    #   稀疏性 —— 维度是好的，只是最小档样本太少，加采样量或调配比即可。
    # 合成一个「退化维度」列表会把后者说成前者，而处置恰好相反。
    structural: list[str] = []
    sparse: list[str] = []
    for dim, d in spread.items():
        total = d["total"] or 1
        down_rate = d["downgraded"] / total
        # 分类**不看** ``degenerate`` 标志：那是「最小档够不够大」的判据，
        # 而结构性退化是「渲染器有没有表达出来」的判据——两者正交。
        # 实测 actual_specificity 正是交叉情形：降级率 28%（结构性），
        # 同时最小档 0.5%（稀疏）。按 degenerate 归类会把它报成
        # 「加采样量即可」，而真实原因是渲染器——加了也白加。
        if dim in W1_DEGENERATE_DIMS and down_rate > 0:
            mark = "  ⚠️ 结构性退化"
            structural.append(dim)
        elif d["degenerate"]:
            mark = "  ⚠️ 最小档过稀"
            sparse.append(dim)
        else:
            mark = ""
        print(f"  {dim:20s} actual={d['actual']}"
              f"  降级 {d['downgraded']}/{total} ({down_rate:.0%})"
              f"  最小档 {d.get('smallest_share', 0):.1%}{mark}")

    if not structural and not sparse:
        print("\n  各维度均落到 ≥2 档且最小档 ≥5%，切片表不会退化成单行")
        return
    if structural:
        print(f"\n  ⚠️ **结构性退化维度：{structural}**")
        print("     这些维度在 W1 下**渲染器结构上表达不出来**——不是画像库缺档，"
              "补画像库解决不了，只能等 W3 的 LLM 改写器。")
        print("     切片分母**必须**用 actual_*：用 persona 的 requested 值算分母"
              "会得出「该维度表现正常」，")
        print("     那是**一个根本没发生的实验有了结论**，比没有这个维度更糟。")
    if sparse:
        print(f"\n  ⚠️ **最小档过稀：{sparse}**")
        print("     这些维度本身是好的（渲染器能表达），只是某一档样本占比 <5%，"
              "切片表里那一行的结论是噪声。")
        print("     处置：加大 -n、调整 --strata 配比，或合并该档——"
              "**不是**渲染器的问题。")


# ══════════════════════════════════════════════════════════════════════
# 人工复核（W1 正样本来源）
# ══════════════════════════════════════════════════════════════════════


def cmd_review(args: argparse.Namespace) -> int:
    root = Path(args.out) if args.out else DEFAULT_ROOT
    items = collect_reviews(root)

    print(f"== 复核队列（源：{root}）==")
    print(f"  待复核 {len(items)} 条")
    if not items:
        print("  没有待复核项：说明这批里没有 unresolved / trailer_suspect，")
        print("  要么全判出来了（好），要么压根没跑到判断点 ④（看 report 的分支分布）")
        return 0

    by_branch = Counter(i.branch for i in items)
    for b, n in by_branch.most_common():
        print(f"    {b:20s} {n}")
    reached = sum(1 for i in items if i.reached_play_page)
    print(f"  走到了播放页 {reached} 条 —— 这些最可能是被规则漏掉的正样本")

    if args.write:
        n = write_review_queue(args.write, items)
        vpath = verdicts_path_for(args.write)
        print(f"\n→ 已写 {n} 条到 {args.write}")
        print(f"  复核员在每行填 verdict（可选：{sorted(VERDICTS)}）"
              f"与 reviewed_by，然后：")
        print(f"    python -m trajectory_pipeline.executor.cli review-queue "
              f"{args.write} --settle")
        print(f"    # ↑ 把填好的裁定抽到裁定档 {vpath}（队列重跑不再擦它）")
        print(f"    python -m trajectory_pipeline.executor.cli review "
              f"--out {root} --verdicts {vpath} --apply")

    if args.show:
        for it in items[:args.show]:
            print(f"\n  [{it.branch}] {it.url}")
            print(f"    落地  : {it.landed_url}")
            print(f"    标题  : {it.page_title}")
            print(f"    video={it.video_tag_count} iframe={it.iframe_count} "
                  f"degraded={list(it.degraded)}")
            print(f"    证据  : {it.evidence}")
            if it.elements:
                print(f"    元素  : {[element_name(e) for e in it.elements[:6]]}")
    return 0


def cmd_downgrade(args: argparse.Namespace) -> int:
    """把**判定不成立**的 outcome 降为 ``unresolved``（取证后的处置）。

    ⚠️ **默认 dry-run。** 降级改的是结论，而 ``purge-run`` 之外没有
    反向操作——先看清单，确认了再 ``--apply``。

    判据与动作是分开的：**动作**在 :mod:`downgrade`（证据戳、ledger
    记账、``visits[].success`` 同步），**判据**在命令行。这么分是因为
    三批数据三种判据而处置动作只有一份——2026-10-10 那三个一次性脚本
    各自实现了一遍处置，于是其中一份的匹配条件一放宽就多降了 8 条。
    """
    root = Path(args.out) if args.out else DEFAULT_ROOT
    patterns: list[re.Pattern[str]] = []
    for raw in args.evidence or ():
        try:
            patterns.append(re.compile(raw))
        except re.error as exc:
            print(f"[stop] --evidence 正则不合法 {raw!r}：{exc}", file=sys.stderr)
            return 2
    if args.url and patterns:
        print("[stop] --url 与 --evidence **不要同时给**：两个条件是 OR 还是 "
              "AND 取决于实现，而这种含糊正是那 8 条误伤的入口。"
              "\n       要按 URL 挑就只用 --url；要按判定正文挑就只用 "
              "--evidence（它已足够精确）。", file=sys.stderr)
        return 2
    if not args.url and not patterns:
        print("[stop] 得给 --url 或 --evidence 之一", file=sys.stderr)
        return 2
    # ⚠️ **必须在碰盘之前校验**。理由必填这条原先落在
    # ``apply_downgrades`` 里，于是它要**先把整个存档目录走一遍**、
    # 撞上第一条命中才抛——而抛出来是裸 traceback，看起来像崩溃，
    # 实际上只是一次参数写漏。参数校验全在这一段里做完。
    if not (args.reason or "").strip():
        print("[stop] 降级必须给 --reason：它是这条日后唯一的依据",
              file=sys.stderr)
        return 2

    # ⚠️ **两条路都要带上分支过滤**（2026-10-28 修）：原先 ``--url`` 那条路
    # **静默忽略** ``--branch`` ⇒ ``--url`` 命中的 URL 上**别的分支**
    # （``not_play_site`` / ``login_required`` …）会跟着一起降级。
    # 实测那批数据里一个 URL 挂着 11 条 ``not_play_site`` + 4 条
    # ``unreachable_hard`` ⇒ 不限分支就是误伤 11 条真负样本。
    select = (downgrade_mod.select_by_url(*args.url, branches=args.branch or None)
              if args.url
              else downgrade_mod.select_by_evidence(
                  patterns, branches=args.branch or None))
    summaries = downgrade_mod.apply_to_root(
        root, select=select, reason=args.reason or "", dry_run=not args.apply)

    if not summaries:
        print("没有匹配的 outcome —— 归档可能已被降过（幂等），或判据不匹配")
        return 0
    verb = "降级" if args.apply else "**将**降级"
    layers: dict[str, list[dict]] = {}
    for s in summaries:
        layers.setdefault(str(s.get("layer") or "原档"), []).append(s)
    head = " · ".join(
        f"{name} {sum(x['downgraded'] for x in items)} 条（{len(items)} 份文件）"
        for name, items in layers.items())
    print(f"== {verb} → {downgrade_mod.TARGET_BRANCH}：{head} ==")
    for s in summaries:
        branches = " ".join(f"{k}×{v}" for k, v in sorted(s["branches"].items()))
        extra = (f" 同步 visits[].success {s['visits']} 处"
                 if s.get("visits") else "")
        layer = str(s.get("layer") or "原档")
        print(f"  {layer} {s['archive']:34s} {s['downgraded']:>3d} 条  "
              f"{branches}{extra}")
    print("\n  两层都改了（2026-10-28 起）：原档记「代码原判 + 处置戳」，"
          "复核档是门禁与报表**实际读的那一份**。")
    print("  ⚠ **别再跑 `review --apply` 去「同步」复核档**——那是**重新合并**，"
          "会把复核档上的新口径 rationale 与 reflection 冲掉")
    if not args.apply:
        print("\n⚠ 这是 dry-run。加 --apply 才落盘。")
    else:
        print("\n⚠ 降级改的是结论。**池行要另撤**（`cli pool-drop`）："
              "顺序是**先改存档、后撤池行**。")
    return 0


def cmd_sync_labels(args: argparse.Namespace) -> int:
    """把存档里**没跟上分支**的 ``branch_label`` 改对。

    ⚠️ **默认 dry-run。** 它改的是**训练资产的一部分**（存档里的标签文本
    会流到 LS 人核卡上），先看清单再 ``--apply``。

    判据在 :mod:`executor.label_sync`：**分支被工具改过、而标签没跟上**。
    ⚠️ **不修「口径文本漂移」的那批**（``unreachable_hard`` 旧文本 ·
    ``login_wall_or_blocked`` 旧文本）——那是两代口径，不是同一份结论的
    两个字段没同步（见 :mod:`executor.branch_eras` 的 e6）。
    """
    root = Path(args.out) if args.out else DEFAULT_ROOT
    summaries = label_sync_mod.sync_to_root(root, dry_run=not args.apply)
    if not summaries:
        print("没有要改的标签 —— 存档里的标签与分支一致（或没有工具改过分支的记录）")
        return 0
    verb = "改" if args.apply else "**将**改"
    total = sum(int(s["fixed"]) for s in summaries)
    print(f"== {verb}标签：{total} 条（{len(summaries)} 份文件）==")
    for s in summaries:
        print(f"  {s['layer']} {s['archive']:34s} {s['fixed']:>3d} 条")
        for fx in s["fixes"][:5]:
            print(f"      {str(fx['url'])[:58]}")
            print(f"        {fx['label_before']!r} → {fx['label_after']!r}")
    if not args.apply:
        print("\n⚠ 这是 dry-run。加 --apply 才落盘。")
    else:
        print("\n⚠ 改完标签要重建产物：`cli build --overwrite` → "
              "`cli task-view --all --overwrite`")
    return 0


def cmd_relabel(args: argparse.Namespace) -> int:
    """把「标签错了但仍是负样本」的记录**改分支**（取证后的处置）。

    ⚠️ **默认 dry-run。** 改判改的是**训练资产**——负样本池是跨 run
    累积的 append-only 资产，池没有反向操作（``purge-run`` 是按 run
    回滚，不是按标签回滚）。先看清单，确认了再 ``--apply``。

    与相邻两条处置路径的分工（互不重叠）：

    * ``cli downgrade``：判定**不成立** → 落 ``unresolved``（**离开**池）；
    * ``cli review --apply``：只对 ``REVIEW_BRANCHES``（反思档）生效——
      「从没判过 → 人判」；
    * **本命令**：判定**成立**但**贴错了支** → 换到正确的负分支
      （**留在**池里）。

    处置动作在 :mod:`relabel`（存档与**池**一起改、ledger 记账），
    **判据在命令行**——与 ``cli downgrade`` 同一分工。
    """
    root = Path(args.out) if args.out else DEFAULT_ROOT
    patterns: list[re.Pattern[str]] = []
    for raw in args.evidence or ():
        try:
            patterns.append(re.compile(raw))
        except re.error as exc:
            print(f"[stop] --evidence 正则不合法 {raw!r}：{exc}", file=sys.stderr)
            return 2
    # ⚠️ **必须在碰盘之前校验**（与 cli downgrade 同款）：理由必填这条
    # 若落在模块里，它要先把整个目录走一遍、撞上第一条命中才抛——
    # 而抛出来是裸 traceback，看起来像崩溃，实际只是一次参数写漏。
    if not (args.reason or "").strip():
        print("[stop] 改判必须给 --reason：它是这条日后唯一的依据",
              file=sys.stderr)
        return 2
    ok, why = relabel_mod.check_target(args.to)
    if not ok:
        print(f"[stop] {why}", file=sys.stderr)
        return 2
    if not (args.url or args.branch or patterns):
        print("[stop] 得给 --url / --branch / --evidence 之一"
              "（不给就是全选——那会改判池里的每一条）", file=sys.stderr)
        return 2

    # 判据组合：**同类 OR、异类 AND**（写死在 help 里，不靠实现去猜）。
    sels: list[Callable[[relabel_mod.Candidate], bool]] = []
    if args.url:
        sels.append(relabel_mod.select_by_url(*args.url))
    if args.branch:
        sels.append(relabel_mod.select_by_branch(*args.branch))
    if patterns:
        sels.append(relabel_mod.select_by_evidence(patterns))

    def _select(cand: relabel_mod.Candidate) -> bool:
        return all(s(cand) for s in sels)

    try:
        summary = relabel_mod.relabel_to_root(
            root, select=_select, to_branch=args.to,
            reason=args.reason or "", dry_run=not args.apply)
    except relabel_mod.RelabelError as exc:
        print(f"[stop] {exc}", file=sys.stderr)
        return 2

    if not summary["relabelled"] and not summary["rejected"]:
        print("没有匹配的记录 —— 判据不匹配，或已改判过（幂等）")
        return 0
    verb = "改判" if args.apply else "**将**改判"
    print(f"== {verb} {summary['relabelled']} 条记录 → "
          f"{summary['to_branch']}（{summary['outcomes']} 条 outcome、"
          f"{summary['pool_rows']} 行池、{len(summary['archives'])} 份存档）==")
    for name, n in sorted(summary["archives"].items()):
        print(f"  {name:38s} {n:>3d} 条")
    if summary["skipped"]:
        print(f"  （另有 {summary['skipped']} 条已是目标分支，跳过）")
    if summary["merged"]:
        print(f"\n⚠ {summary['merged']} 条**并入已有行**：池里已经有同一 "
              f"(task_id, url) 的 {summary['to_branch']} 标签，")
        print("  本次**删掉**贴错标签的那一行，不新建行（同键只能有一行）。")
    if summary["rejected"]:
        print(f"\n⚠ {len(summary['rejected'])} 条**被拒**（未改）：")
        for what, why in summary["rejected"]:
            print(f"  {what}\n      {why}")
    if not args.apply:
        print("\n⚠ 这是 dry-run。加 --apply 才落盘。")
        print("  落盘时**存档与负样本池一起改**——只改一边会让门禁报"
              "「没并池」。")
    else:
        print("\n⚠ 复核档（`.reviewed.json`）若存在也已同步；"
              "下一次 review --apply 会从**原档**重新合并——"
              "原档也改了，所以改判不会被覆盖回去。")
    return 0


def cmd_pool_drop(args: argparse.Namespace) -> int:
    """**撤掉负样本池里的行**（**默认 dry-run**）——按 URL 逐条定。

    什么时候用：某一行池记录的**结论不成立**（门禁的
    ``negative_contradicted_by_success`` 会指出来），而**同 run 里
    其他行是对的** ⇒ 整批回滚会误伤。

    ⚠️ **它只动池，不动存档**——存档侧的结论由 ``cli downgrade`` /
    ``cli relabel`` 改。顺序永远是**先改存档、后撤池行**：反过来的话，
    撤池时存档还写着旧结论 ⇒ 撤掉的那行在存档里还有支撑，看着像撤错了。

    ⚠️ **撤掉的行进 ``pool_dropped.jsonl`` 审计日志**（原行 + 理由 +
    时间）——池是 append-only 资产，撤行是唯一的删除动作，必须留痕。
    """
    root = Path(args.out) if args.out else DEFAULT_ROOT
    if not (args.reason or "").strip():
        print("[stop] 撤池行必须给 --reason：它是这条日后唯一的依据",
              file=sys.stderr)
        return 2
    if not (args.url or args.task_id or args.branch):
        print("[stop] 撤池行必须给判据（--url / --task-id / --branch）"
              "——不给就是全选，而池是 append-only 资产，全选等于清空训练集",
              file=sys.stderr)
        return 2
    try:
        out = pool_drop_mod.drop_from_root(
            root, url_fragments=tuple(args.url or ()),
            task_id=args.task_id, branch=args.branch,
            reason=args.reason or "", dry_run=not args.apply)
    except ValueError as exc:
        print(f"[stop] {exc}", file=sys.stderr)
        return 2

    rows = out["selected"]
    if not rows:
        print("没有匹配的池行 —— 判据不匹配，或已撤过（幂等）")
        return 0
    verb = "撤掉" if args.apply else "**将**撤掉"
    print(f"== {verb} {len(rows)} 行池记录 ==")
    for row in rows:
        print(f"  [{row.get('task_id')}] {row.get('branch')}  "
              f"{str(row.get('url'))[:76]}")
        print(f"      {str(row.get('evidence'))[:110]}")
    if not args.apply:
        print("\n⚠ 这是 dry-run。加 --apply 才落盘。")
        print("  顺序：**先改存档（cli downgrade）→ 再撤池行**。")
    else:
        print(f"\n已撤 {out['dropped']} 行。审计日志：{out['log']}")
        print("接着跑：cli build --overwrite  →  cli check-archives")
    return 0


def cmd_pool_add(args: argparse.Namespace) -> int:
    """把「该进池但还没进池」的真负样本**并进池**（**默认 dry-run**）。

    什么时候用：人工复核把 ``unresolved`` 改判成真负样本之后
    （``cli review --apply``），那一条**必须**有对应的池行——
    「每条分支都必须有对应样本入库」，负样本不是副产品。

    ⚠️ **只并「站得住」的**：三条拒并条件（已拒收 / 与成功记录矛盾 /
    池内同址另有分支）命中就**跳过并打印**——分歧必须暴露给人看，
    不能替人投票。

    ⚠️ **它只动池，不动存档**——存档侧的结论由 ``cli review --apply`` /
    ``cli relabel`` 改。顺序永远是**先改存档、后并池**。
    """
    root = Path(args.out) if args.out else DEFAULT_ROOT
    out = pool_add_mod.add_from_root(root, dry_run=not args.apply)

    cands = out["candidates"]
    ok = [c for c in cands if c.ok]
    skipped = out["skipped"]
    if not cands:
        print("池与存档对得上：没有欠账（已并过的键不重复报）")
        return 0

    verb = "并进" if args.apply else "**将**并进"
    print(f"== {verb} {len(ok)} 条真负样本 ==")
    for c in ok:
        print(f"  {c.describe()}")
        print(f"      {c.evidence[:110]}")
    if skipped:
        print(f"\n== 跳过 {len(skipped)} 条（有分歧，**不替人投票**）==")
        for c in skipped:
            print(f"  {c.describe()}")
            print(f"      理由：{pool_add_mod.refusal_text(c.refuse)}")
            if c.detail:
                print(f"      详情：{c.detail}")
    if not args.apply:
        print("\n⚠ 这是 dry-run。加 --apply 才落盘。")
        print("  顺序：**先改存档（cli review --apply）→ 再并池**。")
    else:
        print(f"\n已并 {out['added']} 行。接着跑："
              "cli build --overwrite  →  cli check-archives")
    return 0


def cmd_review_queue(args: argparse.Namespace) -> int:
    """改**复核队列文件**本身（预填 / 收敛），不动 P1。

    ⚠️ **为什么不并进 ``review``**：``review --apply`` 会写
    ``.reviewed.json``，那是**基于人的判断**、不可回退的动作；
    而预填与收敛只动一份还没提交裁定的工作稿。把两类动作放同一个
    子命令下，误加一个 ``--apply`` 就把「按形态预填」变成
    「把自动判定提交成人工结论」——而后者记的是 ``auto:`` 来源，
    **冒充人看过证据**。
    """
    if not (args.prefill or args.settle):
        print("没指定动作：用 --prefill 和/或 --settle", file=sys.stderr)
        return 2
    path = Path(args.queue)
    if not path.exists():
        print(f"{path} 不存在——先 review --write 导出队列", file=sys.stderr)
        return 2

    rows = [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]

    if args.prefill:
        stats = rq_prefill(rows)
        print(f"预填 {path}")
        for k, n in stats.items():
            if n:
                print(f"    {k:24s} {n}")
        left = sum(1 for r in rows if not str(r.get("verdict") or "").strip())
        print(f"    → 仍留空 {left} 条（有元素，证据够，留给人看）")

    if args.settle:
        n = rq_settle(rows)
        print(f"同 URL 裁定收敛：改动 {n} 行"
              f"（「没证据」档让位于结论档）")
        # ⚠️ **裁定另存成独立文件**（P0-4a）：队列是派生产物、重跑即重建，
        # 而人填的裁定不可重来。同文件兼任两者 ⇒ 一次 `review --write` 静默擦光。
        # 只在 ``--settle`` 时抽：``--prefill`` 填的是 ``auto:`` 来源，
        # 抽进裁定档就等于把自动判定提交成人工结论（见本函数 docstring）。
        vpath = verdicts_path_for(path)
        nv = write_verdicts(vpath, rows)
        print(f"裁定档 {vpath}：{nv} 条非空裁定（队列重跑不再擦它）")
        if nv == 0:
            print("  （还没人填 verdict ⇒ 裁定档为空；填完再跑一次 --settle）")
        print(f"  提交裁定：review --verdicts {vpath} --apply")

    # 原子替换。**先写同目录的 .tmp 再 replace**：直接就地改时，
    # 中途崩了会留下半截 JSON，而下次读它的人看不出是崩了还是格式坏了。
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(tmp, path)
    print(f"已写回 {path}")
    return 0


def _load_verdicts(path: str | Path) -> tuple[dict[str, dict[str, Any]],
                                              list[tuple[str, set[str]]]]:
    """读人工裁定，返回 ``({url: 裁定}, 冲突列表)``。

    ⚠️ **同 URL 的多条裁定必须一致，否则当场中止**。

    队列是**逐存档导出的**，而同一个站点会在多份存档里各出现一次——
    实测 106 行只对应 **21 个唯一 URL**（爱奇艺那一个 URL 就占 20 行）。
    而裁定是按 URL 应用的,于是 ``dict[key] = ...`` 天然是**后者覆盖前者**：
    复核员在第 2 行认真裁了 ``confirm_success``，第 40 行没填或随手填了别的，
    他的判断就被**静默吃掉**，而回填照常成功、一行报错都没有。

    这正是 CLAUDE.md「分歧必须暴露给人看」要挡的那类静默合并。
    取「最后一个」不是策略——它只是文件顺序的副产物。

    顺带把未知裁定在这里就挡掉：:func:`apply_verdicts` 虽然也会抛，
    但那是**逐存档**抛的，抛之前已经有别的存档写完 ``.reviewed.json`` 了，
    留下一半新一半旧。**先全查一遍再动任何文件**。
    """
    verdicts: dict[str, dict[str, Any]] = {}
    seen: dict[str, set[str]] = {}
    bad: list[tuple[str, str]] = []
    with Path(path).open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            v = str(row.get("verdict") or "").strip()
            if not v:
                continue
            key = str(row.get("landed_url") or row.get("url") or "")
            if v not in VERDICTS:
                bad.append((key, v))
                continue
            seen.setdefault(key, set()).add(v)
            verdicts[key] = {"verdict": v,
                             "reviewed_by": str(row.get("reviewed_by") or ""),
                             "note": str(row.get("note") or "")}
    if bad:
        raise ReviewQueueError(
            f"第 {','.join(str(b[0]) for b in bad[:3])}… 行等处出现未知裁定 "
            f"{sorted({b[1] for b in bad})}；可选：{sorted(VERDICTS)}"
        )
    conflicts = [(k, s) for k, s in seen.items() if len(s) > 1]
    return verdicts, conflicts


def _resolve_verdicts_path(raw: str | Path) -> Path:
    """解析 ``--verdicts``：**切成裁定档**，别让人误把队列当裁定读。

    两条判据（P0-4a）：

    - 给的是 ``*.verdicts.jsonl`` ⇒ 就是它。
    - 给的是队列（``*.jsonl``）⇒ 切到 :func:`verdicts_path_for` 的兄弟文件；
      **兄弟存在才切**。存在说明这条工作流已经按新口径跑过（``review-queue
      --settle`` 落过裁定档），此时读队列里的那份会被 `review --write` 覆盖，
      读它就是读一个随时会变的派生产物。兄弟不存在 ⇒ 按原样读，
      **兼容旧队列**（旧口径下裁定就填在队列里，硬切会让历史裁定凭空消失）。
    """
    p = Path(raw)
    if p.name.endswith(VERDICTS_SUFFIX):
        return p
    v = verdicts_path_for(p)
    return v if v.exists() else p


def cmd_apply_review(args: argparse.Namespace) -> int:
    """把人工裁定回填进 P1 存档。

    **写新文件，不原地改**（``<name>.reviewed.json``）。原因与
    :mod:`trajectory_pipeline.executor.archive` 的原子写同源：
    回填是基于一份判断，可能整批作废；覆盖原档就没有回头路了。
    """
    root = Path(args.out) if args.out else DEFAULT_ROOT
    # ⚠️ **``--only``：只回填点名的存档**（2026-10-29）。
    # 没有它时这条命令会把目录里**每一份**原档都重算出一份复核档 ⇒
    # 已有复核档的存档被**原档内容覆盖**（实测 2026-10-24 那轮落了
    # 78 份复核档；第二轮若整目录重算，这 78 份里的 33 处改分支 +
    # 9 处 site_verdict 会被**静默还原成代码原判**）。裁第二轮时
    # 只能用它把范围钉死。
    only: set[str] | None = None
    if getattr(args, "only", None):
        only = {n if n.endswith(".json") else f"{n}.json"
                for n in args.only}
    verdicts, conflicts = _load_verdicts(_resolve_verdicts_path(args.verdicts))
    if conflicts:
        print(f"[stop] 同一 URL 出现了**互相冲突**的人工裁定 {len(conflicts)} 处。"
              f"\n       下面这些必须先定成同一个值——一个站点只有一个结论：")
        for key, seen in conflicts:
            print(f"         {key}\n           取值：{sorted(seen)}")
        print("\n       已中止，**未写任何 .reviewed.json**。")
        return 2

    total = dict.fromkeys(["confirm_success", "confirm_negative",
                           "confirm_not_play_site", "confirm_paywall",
                           "trailer", "skipped", "unreviewed", "ignored",
                           "off_question", "branch_written"], 0)
    written = 0
    broken: list[str] = []
    for path in sorted(root.glob("*.json")):
        if path.name.endswith(REVIEWED_SUFFIX):
            continue
        if only is not None and path.name not in only:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if not isinstance(data, dict) or "outcomes" not in data:
            continue
        # ⚠️ **输入取「生效的那一份」**（2026-10-29）：已有复核档时读
        # **复核档**而不是原档 ⇒ 同一份存档裁第二轮不会把第一轮的人
        # 裁定冲掉（实测 2026-10-24 那轮落了 78 份复核档，第二轮若从
        # 原档重算，这 78 份里 33 处改分支 + 9 处 site_verdict 会被
        # **静默还原成代码原判**——人工判读是一次性动作，不是可重入的）。
        src = path
        prev = path.with_suffix(REVIEWED_SUFFIX)
        if prev.exists():
            try:
                data = json.loads(prev.read_text(encoding="utf-8"))
            except ValueError as exc:
                # ⚠️ **坏复核档不再静默回退**（P0-4b）：回退读原档等于把上一轮
                # 人工裁定无声作废，而命令照常成功——那正是「不可逆资产静默
                # 丢失」。坏档留给人看，这一份跳过，**退出码体现它**。
                print(f"[skip] {prev.name} 读不出来（{exc.__class__.__name__}）"
                      f"——**不复算**，人工裁定可能在这一份里；"
                      f"修好或删掉它再跑", file=sys.stderr)
                broken.append(prev.name)
                continue
            src = prev
            if not isinstance(data, dict) or "outcomes" not in data:
                continue
        merged, stats = apply_verdicts(data, verdicts)
        for k, v in stats.items():
            total[k] = total.get(k, 0) + v
        dst = path.with_suffix(REVIEWED_SUFFIX)
        write_json_atomic(dst, merged, indent=2)
        written += 1

    print(f"回填 {written} 个存档，合计 {dict(total)}")
    if broken:
        print(f"[stop] {len(broken)} 份复核档读不出来，**未复算**（人工裁定可能在里面）："
              f"\n       {', '.join(broken[:5])}{' …' if len(broken) > 5 else ''}"
              f"\n       修好或删掉它们再跑。", file=sys.stderr)
    if only is not None:
        print(f"  （--only 限定：只回填这 {len(only)} 份里的 "
              f"{written} 份；其余存档的复核档**原样不动**）")
    if total["off_question"]:
        # **这一段必须先说**：裁定数 ≠ 写进分支的数。跨判断点的裁定没写
        # branch，只落在 site_verdict 上。不先讲清楚，后面那句
        # 「人工确认的正样本 N 条」会被读成「N 条成了成功样本」。
        print(f"  ⚠ {total['off_question']} 条裁定**跨判断点**，未写 branch，"
              f"结论落在 site_verdict 上。\n"
              f"    人工给的是**站点级**事实，outcome 是**决策单元级**的；"
              f"硬贴会造出决策树（rubric D-5）里不存在的组合，"
              f"实测 15 条因此被 D-5 判成一票否决、门禁 Test同源 当场红。")
    if total["confirm_success"]:
        print(f"  → 人工确认「这站能看」{total['confirm_success']} 条，"
              f"其中 **{total['branch_written']} 条写成了成功样本**"
              f"（source=human，branch_before_review 保留了代码原判）"
              f"，其余降级为 site_verdict")
    if total["confirm_not_play_site"] or total["confirm_paywall"]:
        print(f"  → 人工判定「不是播放站」{total['confirm_not_play_site']} 条、"
              f"「需订阅/付费」{total['confirm_paywall']} 条")
    if any(total.get(k) for k in (
            "confirm_login", "confirm_blocked", "confirm_broken",
            "confirm_partial_free")):
        print(f"  → 精细裁定「登录墙/阻断/损坏/部分免费」"
              f"{total.get('confirm_login', 0)} / "
              f"{total.get('confirm_blocked', 0)} / "
              f"{total.get('confirm_broken', 0)} / "
              f"{total.get('confirm_partial_free', 0)} 条")
    if total["ignored"]:
        print(f"  [warn] {total['ignored']} 条裁定落在**非复核分支**的记录上，"
              f"已原样保留未改。真负样本/成功样本不在复核范围内，"
              f"误改会静默毁掉负样本池的纯度——检查 verdicts 文件是不是对错了存档")

    # ── 并池：写入时的那一半（2026-10-26 · M-40）──────────────
    # 人工把 ``unresolved`` 改判成真负样本 ⇒ **产生了一条新的负样本**
    # ⇒ 它必须有对应的池行（「每条分支都必须有对应样本入库」）。
    # 不在这里并，门禁就报 ``negative_not_pooled``（实测 29 条，
    # 2026-10-26）。**同一次扫描也把历史欠账一起补上**——补账是
    # 幂等的，且省得人记着「还有一条没并」。
    try:
        pooled = pool_add_mod.add_from_root(root, dry_run=False)
    except Exception as exc:                      # noqa: BLE001
        # ⚠️ **不许静默成功**（H-45 / 审查 13 号 P1-5 的实际形态）。
        # 回填**已经落盘**，而池欠着——此时退出码 0 会让上游把「改判做完
        # 但池没并」当成完整成功。而兜底并不能兜住它：门禁的
        # ``negative_not_pooled`` 是 ``DEGRADED``，``Report.ok`` 只看
        # ``FATAL``（``check_root`` 默认退 0），要人主动加
        # ``--fail-on-degraded`` 才看得见。
        #
        # ``add_from_root`` 抛异常只有两个来源：``append_pool_rows`` 的
        # ``CredentialLeak``（P1-4 那道闸）与 ``OSError``。**两者都不是
        # 「偶发、重跑就好」**——前者是内容命中红线，重跑必然再撞；
        # 后者是磁盘 I/O，重跑大概率再撞。所以不走「重试」，也不吞。
        print(f"  [FAIL] 并池失败（{type(exc).__name__}: {exc}）——"
              f"回填**已经落盘**了，池欠着；跑 cli pool-add 看清单")
        print(f"         退出码按失败计（回填已落盘但池没并 = 这一轮不完整）",
              file=sys.stderr)
        return 1
    if pooled["candidates"]:
        print(f"  → 并池：新增 {pooled['added']} 行真负样本"
              f"（回填产生的 + 历史欠账），"
              f"跳过 {len(pooled['skipped'])} 条**有分歧**的")
        for c in pooled["skipped"]:
            print(f"      跳过 {c.describe()}："
                  f"{pool_add_mod.refusal_text(c.refuse)}")
            if c.detail:
                print(f"            {c.detail}")
    return 1 if broken else 0


def cmd_replay(args: argparse.Namespace) -> int:
    """感知层回放：在存档里的真实观察上跑感知实现，**不开浏览器**。

    选档案走 ``archive.select_archives``——与 ``report`` / ``check-archives``
    同一口径。:mod:`~trajectory_pipeline.perception.replay` 本身不 import
    executor（它只把 P1 当数据文件读），挑档案这件事留在这里做。
    """
    root = Path(args.out) if args.out else DEFAULT_ROOT
    picked = [p for p, _reviewed in P1Archive(root).select_archives()]
    if not picked:
        print(f"{root} 下没有 P1 存档")
        return 0

    files = picked[: args.limit] if args.limit else picked
    wanted = ("rule", "llm") if args.perceptor == "both" else (args.perceptor,)

    comparisons: list[Any] = []
    names: list[str] = []
    for path in files:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            print(f"[skip] {path.name} 不是合法 JSON：{exc}")
            continue
        # **逐档构造**：判断点 ① 要目标片名，而片名是**任务的属性**。
        # 取全库第一个非空值是错的——T001 的「功夫」问不到 T018 的片名，
        # 而这种错法不会报错，只会让 ① 选出错的站。
        title = str(doc.get("title") or "")
        built: dict[str, Any] = {}
        for mode in wanted:
            try:
                built[mode] = build_perceptor(mode=mode, target_title=title)
            except Exception as exc:        # 缺后端等：说清缺什么，不静默退回
                print(f"[skip] {path.name} 的 {mode} 版没起来：{exc}")
        if not built:
            continue
        comparisons.extend(replay_archive(path, built))
        names = [m for m in wanted if m in built]

    if not comparisons:
        print("没有可回放的单元——存档里既无搜索观察也无访问记录，"
              "或整批都被反爬拦了")
        return 0
    print(format_summary(summarize(comparisons), names))
    print(format_divergences(comparisons, limit=args.show))
    return 0


def cmd_check_archives(args: argparse.Namespace) -> int:
    """存档完整性体检。

    与 ``report`` 的分工：``report`` 说「这批有多少条分支结论」，
    这里说「那些结论背后有没有东西」。两者共用
    :func:`~trajectory_pipeline.executor.archive.select_archives` 挑档案，
    所以不会出现「体检说 4 个档全过、报表说 9 个档里 5 个有问题」。
    """
    root = Path(args.out) if args.out else DEFAULT_ROOT
    report = check_root(root)
    print(format_report(report))
    if args.fail_on_degraded and report.by_severity(Severity.DEGRADED):
        return 1
    return 0 if report.ok else 1


def cmd_compare_drivers(args: argparse.Namespace) -> int:
    """双跑对账（设计方案 04 §6.1）。**只读存档，不开浏览器、不联网。**

    ``--a`` 是基线（当前生产链 obscura），``--b`` 是候选（camofox）。
    退出码：0 = 机械判据全过；1 = 有判据不达标；2 = 有判不了的条目
    （例如基线中位数为 0，比值无从计算）——**「判不了」不等于「过了」**。
    """
    from trajectory_pipeline.executor import dual_run

    a = dual_run.summarize(args.a_label, Path(args.a))
    b = dual_run.summarize(args.b_label, Path(args.b))
    report = dual_run.compare(a, b)
    print(dual_run.format_report(report))
    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        print(f"\n报告已落盘：{out}")
    return {"pass": 0, "fail": 1}.get(report["verdict"], 2)


def _print_sweep(sweep: "pool.StaleSweep | None") -> None:
    """印一行清点账（H-33）。**「没清点」与「清点了没残留」必须分得开**。

    组装层只写不删 ⇒「本轮未产出」的派生产物会留在交付目录里
    （P3 残留 ⇒ 进训练语料）。清点把多出来的移进 ``quarantine/``，
    并把条数与 id 印出来——**「跳过必须看得见」同款纪律**：
    移走的东西看不见，就等于「悄悄删了」。

    ⚠️ **不是删除**：隔离区里的文件原样还在 ⇒ 可逆（搬回原位即可）。
    """
    if sweep is None:
        return
    if sweep.reason:
        print(f"  清点：{sweep.kind} **未清点**（{sweep.reason}）")
        return
    print(f"  清点：{sweep.kind} 留 {sweep.kept} 份 · "
          f"移入隔离区 {sweep.count} 份（本轮未产出的旧产物）")
    if sweep.kept_files != sweep.kept or sweep.moved_files != sweep.count:
        # ⚠️ **「份」是 id 口径**（``views/`` 一个 id = 3 个文件）⇒
        # 盘上的文件数与印出来的份数**不是一回事**。不写这一行 ⇒
        # 读的人拿 ``ls quarantine/views | wc -l`` 一对就以为对不上。
        print(f"    ——「份」是 **id** 口径（视图按样本成组）："
              f"实际文件 留 {sweep.kept_files} 个 · 移 {sweep.moved_files} 个")
    if sweep.moved:
        for name in list(sweep.moved)[:10]:
            print(f"    → {pool.QUARANTINE_DIRNAME}/{sweep.kind}/{name}")
        if len(sweep.moved) > 10:
            print(f"    …另有 {len(sweep.moved) - 10} 份")
        print("    （可逆：文件原样还在 quarantine/，搬回原位即可）")
    if sweep.unclassified:
        print(f"  ⚠️ 认不出 {len(sweep.unclassified)} 份（面读不出）"
              f"——**留在原地等人看**，清点不替人做决定")
        for name in list(sweep.unclassified)[:10]:
            print(f"    · {name}")


def _print_pool_note(root: Path, kind: str) -> None:
    """印一行分池账（方案 23 R3-3）。**读 pool_meta.json，不重算**。

    池变小不是质量变好——旧面退出交付集时，分母会掉一截。不印这一行，
    读报表的人只看到「样本从 131 变成 65」，会以为质量提升了。
    """
    path = Path(root) / "pool_meta.json"
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    section = meta.get(kind) or {}
    legacy = section.get("legacy") or {}
    if not legacy:
        # legacy 空有两种成因：**没数据** vs **有数据但按口径不渲染**。
        # 后者必须印出来——否则「池里没有旧面」会被读成「旧面不存在」，
        # 而真相是「它在，只是默认不重建」。
        skipped = int(section.get("legacy_skipped_now") or 0)
        if skipped:
            print(f"  分池：旧面 {skipped} 份**未重渲染**"
                  f"（只读存量，默认不重建；按需重建加 --include-legacy）")
        return
    total = sum(legacy.values())
    parts = " / ".join(f"{surface} {n}" for surface, n in sorted(legacy.items()))
    print(f"  分池：交付面 {meta.get('delivery_surface')} 保留 "
          f"{section.get('delivery', 0)} 份；"
          f"旧面 {total} 份 → legacy/（{parts}，只读存量）")


def _warn_missing_sidecars(refined_dir: Any, mode: str) -> None:
    """语义渲染已默认开启、但旁挂目录为空/不存在时**显式提示**。

    为什么必须印：默认语义模式下，旁挂缺失会让整批观察**静默回退**
    完整原文——产物与不精炼逐字一致，报表上看起来「一切正常」，
    而人以为「默认已经精简过了」。先把「得跑 refine」说破。
    """
    if mode != observation_view.VIEW_MODE_SEMANTIC or not refined_dir:
        return
    directory = Path(str(refined_dir))
    try:
        has_sidecar = any(directory.glob("*.refined.json"))
    except OSError:
        has_sidecar = False
    if not has_sidecar:
        print(f"  ⚠️ 语义渲染已默认开启，但 {directory} 下没有精炼旁挂 ⇒ "
              f"本批**整条回退完整原文**（不裁剪）；"
              f"先跑 `refine --semantic` 产出旁挂")


def _resolve_view_mode(args: argparse.Namespace) -> str:
    """命令行 → **渲染模式**（三档，默认 ``semantic``）。

    - ``--mode {window,semantic,full}`` 显式给档；
    - ``--semantic`` / ``--no-semantic`` 是旧开关（分别落 ``semantic`` /
      ``full``），留着是为了不打断已有脚本；
    - 都不给 ⇒ **默认 ``semantic``**（按精炼旁挂里模型选出的行逐字重建）。

    ⚠️ **默认档换回 ``semantic``**（2026-12-07）：2026-12-04 曾把默认改成
    ``window``（按 agent 运行时回执的窗口投影，训推同形）；现在按「精简
    优先」换回 ``semantic``。代价照旧：``semantic`` 用「下一步动作的目标」
    （``keep``）预筛观察，训练侧看到的清单比推理时干净；旁挂缺失 / 对不上
    时**整条回退完整原文**（``full``），**不是**回退窗口裁剪。
    """
    explicit = getattr(args, "mode", None)
    if explicit in (
        observation_view.VIEW_MODE_WINDOW,
        observation_view.VIEW_MODE_SEMANTIC,
        observation_view.VIEW_MODE_FULL,
    ):
        return str(explicit)
    flag = getattr(args, "semantic", None)
    if flag is True:
        return observation_view.VIEW_MODE_SEMANTIC
    if flag is False:
        return observation_view.VIEW_MODE_FULL
    return observation_view.DEFAULT_VIEW_MODE


def cmd_build(args: argparse.Namespace) -> int:
    """P1 → P2 → P3 组装。**全离线，不开浏览器。**

    两段可分别跑（``--stage p2`` / ``--stage p3``），因为它们的输入不同：
    ``p2`` 读 P1 存档，``p3`` 读 P2 样本。P1 变了只需重跑 ``p2``；
    只是视图渲染口径改了只需重跑 ``p3``——而 P1 贵、P2 便宜。

    **默认不覆盖已落盘的产物**（同 ``--apply`` 那条纪律：重建批次不该
    悄悄抹掉别人标好的东西）。要重建整批给 ``--overwrite``。

    ⚠️ **读哪一份 P1 由 :func:`select_archives` 决定**（人工复核档优先）。
    这一步以前是 builder 自己 glob 原档，于是同一条 run 有两套结论：
    ``report`` / ``check-archives`` / ``evaluation`` 看复核档，P2 看原档——
    重生成写复核档，而 build 读原档，**跑完重生成 P2 一个字节都不变**。
    解析放在本层（executor 能看见 ``select_archives``，assembler 不能），
    名单显式传给 builder，不破坏 assembler 不 import executor 的契约。

    返回码：**恒为 0**。「跳过」**不算失败**：跳过的条数与原因逐条印出
    （**「跳过」必须看得见**，否则批次看起来只是少了几条），但退出码不变。
    （本 docstring 早期写「1 = 有跳过」，**与实现不符**——函数体里没有
    ``return 1``；2026-11-03 按实现校正。）
    """
    root = Path(args.out) if args.out else DEFAULT_ROOT
    stage = args.stage
    era_filter = getattr(args, "rationale_era", builder.ERA_ALL) or builder.ERA_ALL
    # 旧面默认**不重渲染**（owner 裁定 2026-11-10）：旧面是只读存量，
    # 清过的 legacy 池不该自己长回来。要重建旧批次显式加 --include-legacy。
    include_legacy = bool(getattr(args, "include_legacy", False))
    from trajectory_pipeline.storage import refined_dir as storage_refined_dir

    # 精炼旁挂：**默认接入流程**（owner 2026-12-02）。不给 --refined-dir 时
    # 去 ``output/pipeline/refined/`` 找；没跑过 ``refine`` 就读不到 ⇒
    # 整条回退完整原文（与不精炼时逐字一致，**不裁剪、不猜**）。
    refined_dir = getattr(args, "refined_dir", None)
    if refined_dir is None:
        refined_dir = storage_refined_dir(root)
    # 渲染模式：**默认 semantic**（按精炼旁挂里模型选出的行逐字重建）；
    # ``--mode window`` 走运行时窗口投影，``--mode full`` / ``--no-semantic``
    # 完整保留 P1 原文。
    mode = _resolve_view_mode(args)
    # 只有重建 P2 时才用到旁挂；``--stage p3`` 不碰 refine，不该误报。
    if stage in ("p2", "all"):
        _warn_missing_sidecars(refined_dir, mode)

    if stage in ("p2", "all"):
        picked = [path.name for path, _reviewed in select_archives(root)]
        rep = builder.build_all(source_root=root, target_root=root,
                                overwrite=args.overwrite,
                                archive_filter=picked,
                                era_filter=era_filter,
                                include_legacy=include_legacy,
                                prune_stale=True,
                                refined_dir=refined_dir,
                                mode=mode)
        print(f"P1 → P2：{len(rep.archives)} 份存档，"
              f"切出 {rep.total_samples} 条样本，写出 {rep.total_written} 条")
        degraded = sum(a.degraded for a in rep.archives)
        negatives = sum(a.negatives for a in rep.archives)
        print(f"  降级样本 {degraded} 条（degraded_from 非空，缺件但仍是真实数据）")
        print(f"  真负样本 {negatives} 条（branch ∈ 真负样本分支）")
        print(f"  rationale 口径：pre_action {rep.total_pre_action} 条 / "
              f"post_hoc {rep.total_post_hoc} 条")
        if rep.total_era_skipped:
            print(f"  按口径筛掉 {rep.total_era_skipped} 条"
                  f"（--rationale-era {era_filter}）——它们在名单里，只是没落盘")
        if rep.total_legacy_skipped:
            # **独立一行**：旧面「按口径没渲染」与「按口径筛掉」是两件事，
            # 补救命令也不同（前者 --include-legacy，后者 --rationale-era）。
            print(f"  旧面未重渲染 {rep.total_legacy_skipped} 条"
                  f"（旧面只读存量，默认不重建；按需重建加 --include-legacy）")
        if rep.total_user_prompt_missing:
            # ⚠️ **缺用户轮次 ⇒ 不出样本**（fail-closed，2026-11-27）。
            # 独立一行：与上面「降级 N 条」是**两种结论**——降级是缺件仍
            # 可用，这里是缺件且不可用。合并成一栏会把「被挡掉多少」
            # 读成「有多少是降级的」。处置：重采那条并带上用户原话。
            print(f"  ⚠️ 缺用户轮次 {rep.total_user_prompt_missing} 条"
                  f"（user_prompt 为空）——**不出样本、不进训练集**；"
                  f"手工路径不产生用户原话，用 gen 出的计划跑，"
                  f"或显式给 --user-prompt")
        if rep.total_judgement_untrusted:
            # ⚠️ **判分不可信（H-31）**：LLM 熔断 ⇒ 判断点全程 fail-closed
            # ⇒ 那几条的分支不是站点的性质 ⇒ **不出样本**。
            # 必须显式印：静默少几条会被读成「这批数据少了」，
            # 而真相是「那几条的判分没跑成」。
            print(f"  ⚠️ 判分不可信 {rep.total_judgement_untrusted} 份存档"
                  f"（LLM 熔断，H-31）——**不出样本、不进训练集**；"
                  f"P1 证据原样在盘上，修好后端重跑它们")
        if rep.total_excluded_units:
            # 访问级剔除（R4-2）：整条 unit 访问了任务声明排除的平台。
            # 必须显式印——否则下一批样本数变少会被读成「采集变差了」。
            detail = [
                f"{a.archive}:{unit}({platform})"
                for a in rep.archives
                for unit, platform in a.excluded_detail
            ]
            print(f"  访问级剔除 {rep.total_excluded_units} 条 unit"
                  f"（excluded_platforms，整条剔除）")
            for row in detail[:10]:
                print(f"    {row}")
            if len(detail) > 10:
                print(f"    …另有 {len(detail) - 10} 条")
        if rep.mixed_era:
            # **必须显式印**，不能只躺在数字里：两代混训的后果是
            # 「有时可以未卜先知、有时不行」，而报表上只表现为分数略降。
            print("  ⚠️ 混批：pre_action 与 post_hoc 同时存在。"
                  "要么跑 regenerate-rationales 把旧档重生成，"
                  "要么 --rationale-era pre_action 构同口径批次。"
                  "（旧口径样本的闸门记 not_run——跨口径不判）")
        if rep.total_window_observations:
            # 默认档的账：**切过**的条数必须印出来——产物上它只多一个
            # ``[内容不完整: 本次裁剪]`` 标记，报表上不印就看不见
            # 「这批训练观察有多少不是整页」。
            print(f"  窗口投影 {rep.total_window_observations} 条观察"
                  f"（按 agent 运行时回执的窗口；其中 {rep.total_window_cut} 条"
                  f"被窗口切过，训练文本带 [内容不完整: 本次裁剪]）")
        if rep.total_semantic_observations or rep.total_semantic_fallbacks:
            # 回退后的观察与 full 逐字一致，必须单独计数，避免把
            # 「保留了完整原文」误读成「模型选择成功」。
            print(f"  语义渲染 {rep.total_semantic_observations} 条观察"
                  f"（模型选的内容进了语料）")
            if rep.total_semantic_fallbacks:
                print(f"  ⚠️ 语义渲染回退 {rep.total_semantic_fallbacks} 条观察"
                      f"（无旁挂 / 旧协议 / 对不上原文 ⇒ **整条回退全文**）"
                      f"——回退的那条**不是**模型选的，"
                      f"查旁挂（`refine --semantic`）与协议版本")
        bad = [a for a in rep.archives if a.sample_count == 0]
        if bad:
            print(f"\n切不出样本的存档 {len(bad)} 份"
                  f"（坏档或被反爬拦下——后者是正常形态）：")
            for a in bad[:10]:
                why = a.skipped[0] if a.skipped else "无 outcome"
                print(f"  {a.archive}：{why}")
            if len(bad) > 10:
                print(f"  …另有 {len(bad) - 10} 份")
        print(f"  → {rep.sample_dir}")
        _print_sweep(rep.sweep)
        _print_pool_note(root, "samples")

    if stage in ("p3", "all"):
        vrep = views.build_views_from_dir(root=root, overwrite=args.overwrite,
                                          include_legacy=include_legacy,
                                          prune_stale=True)
        print(f"\nP2 → P3：{len(vrep.samples)} 条样本，"
              f"写出 {vrep.total_written} 份视图（每条 {len(views.VIEW_NAMES)} 份）")
        if vrep.total_skipped:
            # 按视图名归组，**不逐条印**。实测二次跑（默认不覆盖）会跳过
            # 196×3 = 588 条，逐条印就是 588 行噪声——门禁一旦天天报同一批
            # 已知项，人就开始整体跳过它，那它存在的意义也没了
            # （同 integrity.py 的 DEGRADED 归组）。
            by_view: Counter = Counter()
            for r in vrep.samples:
                for s in r.skipped:
                    if pool.LEGACY_SKIP_MARK in s:
                        # 旧面未渲染：单独一行印，不混进「已存在」那组——
                        # 两者的补救命令不同，混着印就等于没印。
                        continue
                    name = s.split("_")[-1].split(" ")[0] or "?"
                    by_view[name] += 1
            for name, n in by_view.most_common():
                print(f"  {name} 跳过 {n} 份（已存在或写失败；要重建加 --overwrite）")
        if vrep.total_legacy_skipped:
            print(f"  旧面未重渲染 {vrep.total_legacy_skipped} 条"
                  f"（旧面只读存量，默认不重建；按需重建加 --include-legacy）")
        print(f"  → {vrep.views_dir}")
        _print_sweep(vrep.sweep)
        _print_pool_note(root, "views")

    if stage == "failclosed":
        # ⚠️ **缺件负样本线**（H-41 阶段 3 · 方案 26 §6.4）：fail-closed
        # 的**第三类**训练信号——「故意给不完整观察」的负样本线。
        #
        # ⚠️ **它不进主池**：落点是 ``failclosed_samples/``（与 ``samples/``
        # 平级、不同名）——里面的样本是**故意阉割过的观察**，混进主池
        # 就是往训练集里塞假事实。
        #
        # ⚠️ **必须显式印**：这条线造出来的样本**在报表上与主池长得一样**
        # （都是 P2 形状的 JSON）⇒ 不印就分不出「这批语料里有造出来的
        # 缺件样本」。
        picked_fc = [path.name for path, _reviewed in select_archives(root)]
        fc_results = builder.build_failclosed_all(
            source_root=root, target_root=root,
            overwrite=args.overwrite,
            archive_filter=picked_fc,
            refined_dir=refined_dir,
            mode=mode,
        )
        fc_written = sum(r.written for r in fc_results)
        fc_skipped = sum(len(r.skipped) for r in fc_results)
        fc_counts: Counter = Counter()
        for r in fc_results:
            fc_counts.update(r.cut_counts)
        print(f"缺件负样本线：{len(fc_results)} 份存档，写出 {fc_written} 条"
              f"（跳过 {fc_skipped} 条）")
        for cut_mode, n in sorted(fc_counts.items()):
            label = failclosed.CUT_MODE_LABELS.get(cut_mode, cut_mode)
            print(f"  {cut_mode}（{label}）：{n} 条")
        if fc_written:
            print(f"  ⚠️ 这些是**故意缺件**造出来的样本"
                  f"（`degraded_from` 含 `failclosed_line`）"
                  f"——**不进主池**，训练时要显式挑")
        print(f"  → {builder.failclosed_dir(root)}")

    return 0


def _skip_reason(text: str) -> str:
    """把一条跳过原因**归一**成可归组的形式。

    ⚠️ 原因串有两种形状：``"T001__a1.json: 已存在"``（**ASCII 冒号**）与
    ``"T001__a1 (搜索页采集失败：…)"``（**中文全角冒号**，切不开）。
    原来只按 ASCII 冒号切 ⇒ 全角的那批**每条印一行**——H-33 修好 T 侧
    判据后，「搜索阶段没进决策」一次就是 **81 条**，逐条印就是 81 行噪声；
    门禁一旦天天报同一批已知项，人就开始整体跳过它，那它存在的意义也没了。
    """
    if ":" in text:
        return text.split(":", 1)[1].strip()
    if "(" in text and ")" in text:
        return text[text.index("(") + 1: text.rindex(")")].strip()
    return text


def cmd_task_view(args: argparse.Namespace) -> int:
    """P1 → T 落盘——把 per-Run 完整任务视图渲染出来，给 LS 上传 / 人工复核 / L4 用。

    与 ``cmd_build`` 同款纪律（全离线 / 不开浏览器），但**只跑 T 这一段**。
    T 与 P3 是**两种独立渲染**：P3 是 P2 的另一份渲染（per-unit，给 SFT 训练）；
    T 是 P1 的另一份渲染（per-Run，给 LS 上传 / 复核）。P3 训练契约不动——
    T 单独跑，不依附 ``cmd build``。

    三种调用形态：

    - ``--p1 <file>...`` 渲染指定的 P1 存档（**支持多次**——重跑某几条）；
    - ``--all`` 渲染 ``--out`` 目录下全部 P1 存档（默认根 = executor
      :data:`DEFAULT_ROOT`）；
    - ``--p1`` / ``--all`` + ``--overwrite`` 重建已存在的 T 视图。

    默认不覆盖已落盘的产物（与 ``cmd build`` 同款——重建批次不该把别人
    刚标好的视图抹掉）。

    ⚠️ **``--all`` 走 :func:`select_archives` 解析名单**（人工复核档优先），
    与 ``build`` / ``report`` / ``check-archives`` / ``evaluation`` 同口径。
    以前它直接 glob 目录，于是同一条 run 出**两份 T 视图**：一份来自原档、
    一份来自复核档，而后者的 ``run_id`` 被从文件名派生成了
    ``<run>.reviewed``——那个 id 对不上任何 ``trajectory_id``，是死文件，
    而真正被上传查到的那个名字来自**哪一份**只取决于文件名排序。

    Returns:
        始终 0（与 :func:`cmd_build` 同款纪律——跳过走 stdout 印出，
        不靠退出码传达）。跳过的条数与原因逐组印出——**「跳过」必须
        看得见**，否则批次看起来只是少了几条。
    """
    from trajectory_pipeline.assembler import task_view as tv
    from trajectory_pipeline.common import refine_sidecar
    from trajectory_pipeline.executor.archive import DEFAULT_ROOT

    root = Path(args.out) if args.out else DEFAULT_ROOT
    overwrite = bool(args.overwrite)
    # 旧面默认**不重渲染**（owner 裁定 2026-11-10）——同 cmd_build。
    include_legacy = bool(getattr(args, "include_legacy", False))
    from trajectory_pipeline.storage import refined_dir as storage_refined_dir

    # 精炼旁挂：**默认接入流程**（同 cmd_build）。
    refined_dir = getattr(args, "refined_dir", None)
    if refined_dir is None:
        refined_dir = storage_refined_dir(root)
    # 渲染模式：**默认 semantic**（与 ``build`` 同一个解析器，两条命令默认档必须一致）。
    mode = _resolve_view_mode(args)
    _warn_missing_sidecars(refined_dir, mode)
    if args.all:
        # 整批：**名单由 select_archives 定**（复核档优先）。直接 glob 会让
        # 同一条 run 出两份 T 视图，其中复核档那份的 run_id 被派生成
        # ``<run>.reviewed``——对不上任何 trajectory_id，是死文件。
        picked = [p.name for p, _reviewed in select_archives(root)]
        results = tv.build_all_task_views(
            source_root=root, target_root=root, overwrite=overwrite,
            archive_filter=picked,
            backfill_from_filename=bool(
                getattr(args, "backfill_from_filename", True),
            ),
            include_legacy=include_legacy,
            prune_stale=True,
            refined_dir=refined_dir,
            mode=mode,
        )
        # 跳过原因归组打印（与 cmd_build 的 P3 段同款纪律——
        # 二次跑会跳过 N 条，逐条印是噪声）。
        by_reason: Counter = Counter()
        for r in results.results:
            for s in r.skipped:
                if pool.LEGACY_SKIP_MARK in s:
                    # 旧面未渲染：单独一行印，不混进「已存在」那组。
                    continue
                # s 形如 "T001__a1.json: 已存在" 或 "T001__a1: 缺 payload 键 [...]"
                # 或 "T001__a1 (搜索页采集失败：…)" —— **归一**后做归组
                reason = _skip_reason(s)
                by_reason[reason] += 1
        print(f"P1 → T：{len(results.results)} 份存档，"
              f"写出 {results.total_written} 份 T 视图"
              f"（每份单文件三视图合一）")
        for reason, n in by_reason.most_common():
            print(f"  跳过 {n} 份（{reason}；要重建加 --overwrite）")
        if results.total_legacy_skipped:
            print(f"  旧面未重渲染 {results.total_legacy_skipped} 份"
                  f"（旧面只读存量，默认不重建；按需重建加 --include-legacy）")
        print(f"  → {results.target_dir}")
        _print_sweep(results.sweep)
        _print_pool_note(root, "task_views")
        return 0

    if args.p1:
        for spec in args.p1:
            p = Path(spec)
            if not p.exists():
                print(f"  跳过 {p}（文件不存在）", flush=True)
                continue
            try:
                archive = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                print(f"  跳过 {p}（读档失败 {type(exc).__name__}: {exc}）",
                      flush=True)
                continue
            rep = tv.build_task_view(
                archive, root=root, overwrite=overwrite, source_archive=p.name,
                include_legacy=include_legacy,
                refined=refine_sidecar.load_index(refined_dir, p.name),
                mode=mode,
            )
            if rep.written:
                print(f"  ✓ {rep.trajectory_id} → {p.name}", flush=True)
            else:
                reason = rep.skipped[0] if rep.skipped else "未写"
                print(f"  跳过 {rep.trajectory_id}（{reason}；要重建加 --overwrite）",
                      flush=True)
        # 分池账（方案 23 R3-3）：单文件路径也落一次，别让 pool_meta 只认 --all
        from trajectory_pipeline.storage import task_views_dir
        pool.record_pool(task_views_dir(root))
        return 0

    # 既没传 --p1 也没传 --all：必须二选一
    print("error: 必须传 --p1 <file>... 或 --all", flush=True)
    return 2


class _RefineProgress:
    """精炼**进度日志**（JSONL，一行一事件）。

    为什么要有它：旁挂是**整份档案算完才写**（中途不落半份），stdout 被
    重定向时又是块缓冲 ⇒ 一批跑几十分钟时外面**完全看不到进展**，只能
    靠 CPU 时间猜「活着还是卡住」。这份文件每个事件都立刻落到盘上，
    进程被杀也留得下最后一行——「卡在第几次调用」由此可回答。

    ⚠️ **诊断通道，坏了不打断批次**：写不进去就停用自己并在 stderr
    说一次——静默失效会让运营以为「一切正常」，那比没有这个文件更坏。
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        #: 当前档案名（客户端事件本身不含它，由批次循环逐份更新）。
        self.archive = ""
        self._disabled = False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # 每次运行**覆盖**上一次：两批进度混在一个文件里，
            # 「最后一行」就不再回答「这一批卡在哪」。
            self.path.unlink(missing_ok=True)
        except OSError as exc:
            self._disable(exc)

    def _disable(self, exc: BaseException) -> None:
        self._disabled = True
        print(f"[进度日志不可写] {self.path}: {exc}", file=sys.stderr)

    def event(self, payload: Mapping[str, Any]) -> None:
        """写一条事件。**每行单独 open/append/close**——不持有句柄，
        进程被杀时已写下的行都在。一次调用只有几条事件，开销可忽略。"""
        if self._disabled:
            return
        record: dict[str, Any] = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        if self.archive and "archive" not in payload:
            record["archive"] = self.archive
        record.update(payload)
        try:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            self._disable(exc)


def cmd_refine(args: argparse.Namespace) -> int:
    """P1 → **精炼旁挂**。**要 LLM 后端**（``TRAJECTORY_LLM_*``），但不开浏览器。

    这一步是**离线加工**：读盘上的 P1 存档，让模型挑正文里该保留的行，
    结果落在旁挂（``output/pipeline/refined/<archive>.refined.json``）。
    **P1 一个字不动**——它是取证态，闸门与评分器读的就是它。

    为什么需要它
    ------------
    训练观察默认完整保留 P1 原文，不按字数或条数裁剪。``--semantic``
    让模型删除明显噪声、重复项和冗余，结果仍从 P1 原文逐字重建；
    模型只报编号，不改写、不摘要、不补写。

    三条口径
    --------
    - **有候选才请求**：正文、元素、链接都为空时不发请求。
    - **失败即回退**：解析不出 / 行号越界 / 动作目标没保住 / 输入预算
      不能覆盖全部候选 ⇒ 整条作废，渲染层保留完整原文。
    - **旁挂是派生物**：重跑、换模型、整批丢弃都不影响证据链。

    批次预算
    --------
    ``--max-calls`` 是**整批**的发请求上限（默认 200）。超了就停，
    **剩下的档案不精炼**（训练观察仍保留全文）——并且**必须印出来**：
    静默少一半是本仓库最贵的那类 bug（报表看不出异常）。

    Returns:
        0 = 跑完；2 = **没配后端**（不静默跳过——那样会让人以为
        「精炼过了但效果不好」，而真相是压根没跑）；
        1 = **发过请求的条目全部失败**（后端配着但**用不了**，如 key 失效
        ⇒ http:401 ⇒ 熔断）⇒ 本批**一条都没精炼**，产物与没精炼时逐字
        一致 ⇒ 报表上**看不出任何异常** ⇒ 必须用退出码说破（H-39）。
    """
    from trajectory_pipeline.common import refine_sidecar
    from trajectory_pipeline.refine import reader as refine_reader
    from trajectory_pipeline.refine import refiner as refine_refiner
    from trajectory_pipeline.refine.prompt import REFINE_PROMPT_VERSION
    from trajectory_pipeline.storage import refined_dir as storage_refined_dir

    root = Path(args.out) if args.out else DEFAULT_ROOT
    out_dir = (
        Path(args.refined_dir) if args.refined_dir
        else storage_refined_dir(root)
    )
    #: **语义模式**（H-41 阶段 2）：正文 / 元素 / 链接**三段都由模型选**，
    #: 渲染层按模型的选择逐字重建，**没有字数硬顶**。
    semantic = bool(getattr(args, "semantic", False))

    if args.p1:
        files = [Path(p) for p in args.p1]
    else:
        # 整批：**名单由 select_archives 定**（复核档优先）——同
        # cmd_build / cmd_task-view 的口径，别自己 glob。
        files = [p for p, _reviewed in select_archives(root)]
    if args.limit:
        files = files[: args.limit]
    if not files:
        print(f"{root} 下没有 P1 存档")
        return 0

    # ── 计划（不花钱的部分先算出来）──────────────────────────────
    plans: list[tuple[Path, dict[str, Any], list[Any]]] = []
    would_call = 0
    for path in files:
        try:
            archive = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"[skip] {path.name}: 读档失败 {type(exc).__name__}: {exc}")
            continue
        if not isinstance(archive, dict):
            print(f"[skip] {path.name}: 不是 JSON 对象")
            continue
        specs = refine_reader.iter_observations(archive, semantic=semantic)
        plans.append((path, archive, specs))
        # ⚠️ **按候选集键去重**——真跑的时候同一份**候选集**只发一次请求
        # （候选集一样 ⇒ 精炼结果一样）。计划阶段**必须按同一口径**算：
        # 之前这里逐条算，而打印的字写着「正文键去重后逐份算的」——
        # 实测 35 vs 实际 24，**多报 45%**。而这个数是运营方用来估
        # `--max-calls` 的（估大了 ⇒ 预算不够 ⇒ 一半档案被丢弃）。
        #
        # ⚠️ 去重范围是**每份档案内部**：真跑时旁挂也是**每份一份**
        # （同一份候选集出现在两份档案里 ⇒ 两边各发一次，各存一条）。
        #
        # ⚠️ **键是候选集哈希，不只是正文哈希**（H-41 阶段 3）：三段协议
        # 选的是正文 + 元素 + 链接 ⇒ 同一份正文在不同步上的元素 / 链接
        # 集合可以不同 ⇒ 那是**两份候选集** ⇒ 各发一次（实测 +8.9%）。
        seen_keys: set[str] = set()
        for spec in specs:
            key_body, cand_body, limit, elem_cands, link_cands = _refine_inputs(
                spec, semantic=semantic,
            )
            key = refine_sidecar.selection_key(
                key_body, elements=elem_cands, links=link_cands,
            )
            if key in seen_keys:
                continue
            if refine_refiner.needs_refine(
                cand_body, limit,
                semantic=semantic,
                elements=elem_cands, links=link_cands,
            ):
                seen_keys.add(key)
                # 分段后一份候选可能发**多次**请求 ⇒ 计划数按真实段数算，
                # 否则 ``--max-calls`` 会被悄悄低估（一段一请求）。
                would_call += refine_refiner.estimate_calls(
                    cand_body, limit,
                    semantic=semantic,
                    elements=elem_cands, links=link_cands,
                )
    print(f"精炼计划：{len(plans)} 份存档，"
          f"约 {would_call} 次 LLM 请求"
          f"（候选集键去重后逐份算的）")
    if semantic:
        print(f"  模式：**语义**（正文 / 元素 / 链接三段都由模型选，"
              f"没有字数硬顶）")
    print(f"  旁挂落点：{out_dir}")
    if args.dry_run:
        print("  --dry-run：不发请求、不写盘")
        return 0

    # ── 后端（没有就是没有，不猜）────────────────────────────────
    try:
        from trajectory_pipeline.llm.client import LLMClient, LLMConfig
        cfg = LLMConfig.from_env()
    except Exception as exc:                     # 未配齐或配置不合法
        print(f"[FAIL] LLM 后端不可用：{type(exc).__name__}: {exc}")
        print("       精炼需要 TRAJECTORY_LLM_BASE_URL / _MODEL / _API_KEY。")
        return 2
    breaker = _make_circuit_breaker()
    # 进度日志：默认落在旁挂目录（``_progress.jsonl``），``--no-progress-log`` 关。
    # ⚠️ **在 build 客户端之前建**：客户端构造时就要拿到钩子——第一批
    # 调用发生在循环里，那时再补钩子就漏掉最前面的调用。
    progress: _RefineProgress | None = None
    if not getattr(args, "no_progress_log", False):
        raw_progress = getattr(args, "progress_log", None)
        progress = _RefineProgress(
            Path(raw_progress) if raw_progress else (out_dir / "_progress.jsonl")
        )
        progress.event({
            "event": "run_start",
            "archives": len(plans),
            "planned_calls": would_call,
            "semantic": semantic,
            "out_dir": str(out_dir),
        })
    client = LLMClient(
        cfg, breaker=breaker,
        progress=None if progress is None else progress.event,
    )

    # ⚠️ **预算不够的失败是「静默」的**：请求成功、正文为空
    # （``finish_reason=length`` + ``content=null``），症状像「后端坏了」。
    # 精炼层会**换大预算重试一次**，但仍要在这里**说一次**——
    # 一次都没说，运营方会以为「精炼效果不好」，而真相是压根没拿到正文。
    if int(getattr(cfg, "max_tokens", 0) or 0) < refine_refiner.RECOMMENDED_MAX_TOKENS:
        print(f"[提示] TRAJECTORY_LLM_MAX_TOKENS={cfg.max_tokens}："
              f"实测 {refine_refiner.RECOMMENDED_MAX_TOKENS} 才够"
              f"（推理模型的思考与正文共用这一个预算，8192 会被吃光 ⇒ "
              f"finish_reason=length + 正文为空）。"
              f"预算用尽的条目会自动换大预算重试一次，"
              f"但仍建议显式设 {refine_refiner.RECOMMENDED_MAX_TOKENS}。")

    max_calls = int(getattr(args, "max_calls", 0) or 0)
    calls_used = 0
    #: **真正打出去的 HTTP 请求数**（含客户端内部重试）。与 ``calls_used``
    #: 的差 = 失败后重发的次数——那部分时间是真花掉的，不报出来就等于
    #: 「批次只发了 N 个请求」的错觉（实测：一条 620.9s 的调用是
    #: 「600s 超时 + 重发成功」，而精炼层的 ``retried`` 是 0）。
    attempts_used = 0
    written = 0
    skipped = 0
    discarded = 0
    retried = 0
    #: **有分段失败的条目数**（安全回退：失败段整段保留，压缩率会降）。
    #: 单独计数并印出来——「精炼成功但少压了几段」与「全段成功」在
    #: 报表上不能长得一样。
    chunk_fallbacks = 0
    budget_hit = False
    tally: Counter = Counter()
    #: **发过请求**的条目数（区分「压根没跑」与「跑了但没成」——H-39）。
    attempted = 0
    #: 发过请求**且失败**的条目数。
    failed_attempted = 0
    #: 失败原因的**类别**分布（`http:401` / `circuit` / `budget` / 模型质量）。
    fail_reasons: Counter = Counter()

    for path, archive, specs in plans:
        title = str(archive.get("title") or "")
        focus = (title,) if title else ()
        entries: dict[str, dict[str, Any]] = {}
        local: Counter = Counter()
        if progress is not None:
            # 后续客户端事件自动带上这个档案名（见 ``_RefineProgress.event``）。
            progress.archive = path.name
            progress.event({"event": "archive_start", "entries": len(specs)})
        for spec in specs:
            key_body, cand_body, limit, elem_cands, link_cands = _refine_inputs(
                spec, semantic=semantic,
            )
            # ⚠️ **键 = 候选集哈希**（H-41 阶段 3）：三段协议下模型选的是
            # 正文 + 元素 + 链接 ⇒ 键必须覆盖这三样。只按正文哈希 ⇒
            # **A 步的选择被贴到 B 步上**（实测：13 条回退里 12 条）。
            key = refine_sidecar.selection_key(
                key_body, elements=elem_cands, links=link_cands,
            )
            if key in entries:
                # 同一份候选集在本档里出现多次 ⇒ 精炼结果一样 ⇒ 只做一次。
                continue
            if refine_refiner.needs_refine(
                cand_body, limit,
                semantic=semantic,
                elements=elem_cands, links=link_cands,
            ):
                # 分段会把一次候选拆成多次请求 ⇒ 预算判据用**段数**，
                # 不用「一次候选 = 一次请求」的旧口径。
                est_calls = refine_refiner.estimate_calls(
                    cand_body, limit,
                    semantic=semantic,
                    elements=elem_cands, links=link_cands,
                )
                if max_calls and calls_used + est_calls > max_calls:
                    budget_hit = True
                    break
                outcome = refine_refiner.refine_body(
                    client, cand_body,
                    focus=focus, keep=spec.keep,
                    url=str(spec.observation.get("url") or ""),
                    title=str(spec.observation.get("page_title") or ""),
                    limit=limit,
                    elements=elem_cands, links=link_cands,
                    semantic=semantic,
                )
                if outcome.call:
                    calls_used += int(outcome.call.get("chunks") or 1)
                    attempts_used += int(outcome.call.get("attempts") or 0)
                    attempted += 1
                if outcome.source == "failed":
                    failed_attempted += 1
                    fail_reasons[_refine_reason_head(outcome.error)] += 1
            else:
                # 规则层够用 ⇒ 不发请求（也不占预算）。
                outcome = refine_refiner.refine_body(
                    client, cand_body, focus=focus, keep=spec.keep,
                    limit=limit, elements=elem_cands, links=link_cands,
                    semantic=semantic,
                )
            local[outcome.source] += 1
            if outcome.chunks_failed:
                chunk_fallbacks += 1
            entries[key] = {
                "selection_key": key,
                # ⚠️ **正文哈希只是留痕**（不是索引键）：同一份正文可以
                # 有多条记录（元素 / 链接集合不同 ⇒ 候选集不同 ⇒ 键不同）。
                "body_key": refine_sidecar.body_key(key_body),
                "source": outcome.source,
                "kept": list(outcome.lines),
                # ⚠️ **元素 / 链接也是模型选的**（H-41 阶段 2）：语义模式
                # 下它们**没有条数上限**，那条 10 / 4 的硬顶就是截断。
                "elements": [
                    {"role": r, "name": n} for r, n in outcome.elements
                ],
                "links": [
                    {"text": t, "href": h} for t, h in outcome.links
                ],
                "dropped": outcome.dropped,
                "candidates": outcome.candidates,
                # ⚠️ **两笔账**（H-41）：「一共有多少候选」与「实际给了
                # 模型多少」是两个事实——混算成 ``dropped`` 就分不出
                # 「模型不想要」与「我们自己没给它看」。
                "candidates_shown": outcome.candidates_shown,
                "error": outcome.error,
                "call": dict(outcome.call),
                # 分段精炼统计（输入侧切分）：分段数 / 失败段数。
                # 失败段按安全回退**整段保留**，所以「有些段失败」不等于
                # 「这条没精炼」——两者要在旁挂里分得开。
                "chunks_total": outcome.chunks_total,
                "chunks_failed": outcome.chunks_failed,
                # ⚠️ **逐条记协议版本**：渲染层靠它分「这条是三段协议
                # 产出的」与「这条只选了正文」。老协议只有正文 ⇒ 语义
                # 渲染不能用它选元素 ⇒ 整条回退全文。
                # 「正文用模型的、元素用规则的」那种混口径观察）。
                "protocol": (
                    refine_sidecar.ENTRY_PROTOCOL
                    if semantic
                    else refine_sidecar.ENTRY_PROTOCOL_LEGACY
                ),
            }
        if budget_hit:
            # ⚠️ **这一份的条目一条都不落盘**（`continue` 掉了）——
            # 所以**不能**把它们算进最终计数：报表说「成功 55」而盘上
            # 只有 47 条，就是这条纪律被破了（「静默少一半是本仓库最贵
            # 的那类 bug」）。单算一份，报出来。
            print(f"[预算用尽] {path.name} 之后不再精炼"
                  f"（--max-calls {max_calls}）："
                  f"已算的 {sum(local.values())} 条**不落盘**，训练观察保留全文")
            skipped += 1
            discarded += sum(local.values())
            if progress is not None:
                progress.event({
                    "event": "archive_done",
                    "written": False,
                    "budget_hit": True,
                    "entries": sum(local.values()),
                })
            continue
        tally.update(local)
        retried += sum(
            1 for e in entries.values()
            if (e.get("call") or {}).get("retried")
        )
        payload = refine_sidecar.make_payload(
            path.name, entries, prompt_version=REFINE_PROMPT_VERSION,
        )
        refine_sidecar.write_sidecar(
            refine_sidecar.sidecar_path(out_dir, path.name), payload,
        )
        written += 1
        if progress is not None:
            progress.event({
                "event": "archive_done",
                "written": True,
                "entries": len(entries),
                # 有分段失败的条目数（安全回退，压缩率会降）。
                "chunks_failed": sum(
                    1 for e in entries.values() if e.get("chunks_failed")
                ),
            })

    print(f"精炼完成：{written} 份旁挂，{calls_used} 次 LLM 请求")
    if attempts_used > calls_used:
        print(f"  ⚠️ 实际发出 {attempts_used} 个请求："
              f"多出的 {attempts_used - calls_used} 个是**失败后重发**"
              f"（客户端内部重试）——那段时间是真花掉的")
    print(f"  落盘统计：成功 {tally['llm']} 条 / 规则层够用 "
          f"{tally['not_needed']} 条 / 失败 {tally['failed']} 条")
    if discarded:
        print(f"  ⚠️ 另有 {discarded} 条**已算但没落盘**"
              f"（批次预算用尽时那份档案整份丢弃）——不在上面的落盘统计里")
    if chunk_fallbacks:
        print(f"  ⚠️ {chunk_fallbacks} 条**有分段失败**（安全回退：失败段整段"
              f"保留原文，压缩率下降但不丢内容）——明细见旁挂 "
              f"chunks_failed")
    if retried:
        print(f"  ↻ {retried} 条**预算用尽后换大预算重试**过"
              f"（建议把 TRAJECTORY_LLM_MAX_TOKENS 设成 "
              f"{refine_refiner.RECOMMENDED_MAX_TOKENS}）")
    if tally["failed"]:
        print("  ⚠️ 失败的那些**整条作废** ⇒ 渲染层保留完整原文"
              "（不是「用了一半」）")
    if fail_reasons:
        # ⚠️ **失败原因必须分类报出来**（H-39）：「失败 22 条」这句话
        # 不告诉人**是谁**在失败 —— 2026-11-17 实测：后端 key 失效
        # （http:401）→ 熔断打开（circuit）→ 19 条压根没发请求，
        # 三种混在一个数里，看的人只会当成「模型效果不好」。
        breakdown = "、".join(
            f"{reason} × {count}" for reason, count in fail_reasons.most_common()
        )
        print(f"  ⚠️ 失败原因分布：{breakdown}")
    if budget_hit:
        print(f"  ⚠️ 批次预算用尽（--max-calls {max_calls}）："
              f"剩下的档案**没精炼**，训练观察保留全文")
    print(f"  → {out_dir}")
    print("  下一步：build --stage p2 --refined-dir "
          f"{out_dir} / task-view --refined-dir {out_dir}")
    if progress is not None:
        # 批次级事件不该被贴上「最后一份档案」的名字。
        progress.archive = ""
        progress.event({
            "event": "run_end",
            "written": written,
            "calls_used": calls_used,
            "attempted": attempted,
            "failed": failed_attempted,
            "discarded": discarded,
            "skipped": skipped,
        })
    # ⚠️ **一条都没成 ⇒ 退 1**（H-39）：「压根没跑」与「跑了但没成」
    # 必须长得不一样。全部失败时旁挂里的 ``kept`` 全空 ⇒ 渲染层
    # **完整保留原文** ⇒ 产物与没精炼时**逐字一致** ⇒ **报表上完全
    # 看不出异常**（这正是设计 §5「没配后端 ⇒ 退 2，不静默跳过」
    # 要防的那类误读，只是这次后端**配了、但 key 失效了**）。
    if attempted and failed_attempted == attempted:
        print(f"  ⛔ 发过请求的 {attempted} 条**全部失败** ⇒ 本批**一条都没精炼**"
              f"（渲染层会保留完整原文）")
        return 1
    return 0


def _refine_reason_head(error: str) -> str:
    """精炼失败的**原因类别**（不是全文）。

    ⚠️ **只取前缀**：模型质量类的错误文本里可能带页面正文片段，
    全文打出来既吵又漏页面内容。

    ⚠️ ``http`` 保留状态码（``http:401`` 与 ``http:404`` 的处置方向
    完全不同：一个是凭据过期，一个是模型名写错）。
    """
    text = str(error or "").strip()
    if not text:
        return "未记录原因"
    prefix, _, rest = text.partition(":")
    prefix = prefix.strip().lower()
    if prefix == "http":
        code = "".join(ch for ch in rest if ch.isdigit())[:3]
        return f"http:{code}" if code else "http"
    if prefix in ("transport", "circuit", "budget", "shape"):
        return prefix
    return "模型质量"


def _refine_limit(spec: Any, *, semantic: bool = False) -> int | None:
    """训练视图没有字数上限；保留参数形状供既有调用方透传。"""
    return None


def _refine_inputs(
    spec: Any,
    *,
    semantic: bool,
) -> tuple[str, str, int | None, list[tuple[str, str]], list[tuple[str, str]]]:
    """这条观察的精炼输入。

    Returns:
        ``(键正文, 候选正文, 上限, 元素候选, 链接候选)``。

    ⚠️ **两份正文不是同一个东西**（H-41 阶段 2）：

    - **键正文** = 完整正文（``spec.body``）——旁挂按它**加候选集**算键
      （:func:`trajectory_pipeline.common.refine_sidecar.selection_key`），
      渲染层也按**同一份**算（两边必须一致，否则「按 A 的候选集去查
      B 的精炼」⇒ 白跑一趟）。
    - **候选正文** = 只在「这次真的渲染正文」时才是完整正文——读步
      （``interactive`` / ``links``）**不渲染正文** ⇒ 不摆正文候选给
      模型。模型选了**不渲染**的东西 ⇒ 渲染层逐字核对不过 ⇒ 整条回退
      ⇒ 白花一次调用，还多一条「模型不听话」的假账。

    ⚠️ **元素 / 链接候选与渲染层同一份**
    （:mod:`trajectory_pipeline.common.view_candidates`）——两份实现漂了
    不报错，只是「模型报的第 7 号」与「渲染层找的第 7 号」不是同一个
    东西 ⇒ 训练样本里出现「模型选了 A、渲染层放进 B」。
    ⇒ 这份候选集**同时是索引键的一部分** ⇒ 两边必须**逐字一致**。

    ⚠️ **语义模式才摆元素 / 链接**；legacy 模式的精炼只管正文。
    """
    from trajectory_pipeline.common import view_candidates
    from trajectory_pipeline.common.elements import vocabulary_of_archive_elements

    obs = spec.observation or {}
    has_body, has_elements, has_links = view_candidates.read_blocks(
        obs.get("read")
    )
    full_body = str(spec.body or "")
    cand_body = full_body if has_body else ""
    elements: list[tuple[str, str]] = []
    links: list[tuple[str, str]] = []
    if semantic:
        raw_elements = list(obs.get("interactive_elements") or ())
        raw_links = list(obs.get("links") or ())
        if has_elements:
            elements = [
                (c.role, c.name)
                for c in view_candidates.element_candidates(
                    raw_elements,
                    vocabulary=vocabulary_of_archive_elements(raw_elements),
                    filter_noise=False,
                    deduplicate=False,
                    drop_short=False,
                )
            ]
        if has_links:
            links = [
                (c.text, c.href)
                for c in view_candidates.link_candidates(
                    raw_links, filter_noise=False, deduplicate=False,
                )
            ]
    return (
        full_body,
        cand_body,
        _refine_limit(spec, semantic=semantic),
        elements,
        links,
    )


def _derived_products(root: Path, run_id: str) -> tuple[Path, ...]:
    """一个 run 的**派生产物**（P2 样本 / P3 视图 / T 视图）。

    为什么回滚要连它们一起删
    ------------------------
    P1 存档删了、负样本池行删了，**派生的训练数据却留在原地**——
    那批样本的标签已经被判为「前提不成立」，却还躺在 ``samples/`` 里，
    等着被渲染进 P3、被上传给 Label Studio、被喂进 SFT。

    而且它们**再也重建不了**：源存档没了，重建只会跳过（造不出新样本），
    于是这批旧样本就成了永久的、与 catalog 漂移的僵尸——训练集里一半
    样本带新工具声明、一半带旧的，而**报告上看不出任何异常**。

    ⚠️ 2026-10-20 实测：盘上 19 条孤儿样本就是这么来的——3 个 run 被
    回滚过，而当时的 ``purge-run`` 只删存档与池行。更麻烦的是**那条命令
    当时也清不掉它们**：它只数 P1 存档，于是报「这个 run_id 下没有东西」
    就退出了，孤儿**永久留下**。本函数的存在就是为了让回滚能收干净。

    ⚠️ 三个目录的**路径权威**分别在
    :func:`trajectory_pipeline.assembler.builder.samples_dir`、
    :func:`trajectory_pipeline.storage.views_dir`、
    :func:`trajectory_pipeline.storage.task_views_dir`——本函数只调它们，
    **不自己拼字面量**（改存储布局只动那三处）。

    ⚠️ ``run_id`` 会被拼进 glob 模式，所以这里**限制字符集**：glob 里的
    ``*``/``?``/``[`` 会匹配到别的 run。这条命令会**删文件**，匹配面必须
    收紧。
    """
    run_id = (run_id or "").strip()
    if not run_id or any(
        ch not in (string.ascii_letters + string.digits + "_-") for ch in run_id
    ):
        return ()

    from trajectory_pipeline.assembler import pool
    from trajectory_pipeline.storage import task_views_dir, views_dir

    sample_dir = builder.samples_dir(root)
    p3_dir = views_dir(root)
    t_dir = task_views_dir(root)
    targets = [
        (f"*__{run_id}__*.json", sample_dir),
        (f"*__{run_id}__*.json", p3_dir),
        (f"*__{run_id}.json", t_dir),
    ]
    # 分池（方案 23 R3-3）：旧面派生产物已被挪进 ``legacy/<surface>/<kind>/``。
    # 不回滚它们，purge 会把「源档已删、派生还在」的孤儿留在归档里——
    # 与 2026-10-20 那批 19 条孤儿同一类问题，只是换了个目录。
    legacy_root = root / pool.LEGACY_DIRNAME
    if legacy_root.is_dir():
        for surface_dir in sorted(legacy_root.iterdir()):
            if not surface_dir.is_dir():
                continue
            targets.extend([
                (f"*__{run_id}__*.json", surface_dir / sample_dir.name),
                (f"*__{run_id}__*.json", surface_dir / p3_dir.name),
                (f"*__{run_id}.json", surface_dir / t_dir.name),
            ])

    out: list[Path] = []
    for pattern, directory in targets:
        if directory.is_dir():
            out.extend(directory.glob(pattern))
    return tuple(sorted(set(out)))


def cmd_purge_run(args: argparse.Namespace) -> int:
    """回滚一个 run——**存档、派生产物与它并进池的负样本一起删**。

    默认**只列不删**（``--apply`` 才真删）。这条命令动的是负样本池
    与训练样本，删错了不可逆——所以默认口径必须是「先看清楚」。

    什么时候该用：某个 run 的**前提**错了，于是它整批结论都不成立。
    实测（2026-10-09）：``run`` 少给 ``--title`` 就拿 ``T001`` 当片名，
    搜成「轮胎 T001」，产出 6 条 ``not_play_site``——那些站确实不是
    T001 轮胎的观看页（标签对检索式是真的），但它们要表达的是
    「这里看不了《功夫》」，而**存档里看不出任何异常**。

    什么时候**不该**用：个别几条标签被证明错了（``check-archives``
    的 ``negative_contradicted_by_success`` 会指出来）。那种按 URL
    逐条定，不要整批回滚——同 run 里可能有完全正确的结论。
    """
    root = Path(args.out) if args.out else DEFAULT_ROOT
    store = P1Archive(root)
    try:
        archives, rows = store.purge_run(args.run_id)
    except ValueError as exc:
        print(f"[FAIL] {exc}")
        return 2
    derived = _derived_products(root, args.run_id)

    print(f"run_id = {args.run_id}   根目录 = {root}")
    print(f"\n存档（{len(archives)}）:")
    for path in archives:
        print(f"  {path.name}")
    print(f"\n负样本池行（{len(rows)}）:")
    for row in rows:
        print(f"  [{row.get('branch')}] {str(row.get('url'))[:78]}")
        print(f"      {str(row.get('evidence'))[:110]}")
    print(f"\n派生产物 · P2 样本 / P3 视图 / T 视图（{len(derived)}）:")
    for path in derived:
        try:
            shown = path.relative_to(root)
        except ValueError:
            shown = path
        print(f"  {shown}")
    if not archives and not rows and not derived:
        print("\n这个 run_id 下没有东西。run_id 是存档文件名里 __ 后半段"
              "（T001__b3a3548a.json → b3a3548a），别把整条 task_id 填进来。")
        return 1

    if not args.apply:
        print("\n以上为**预演**。确认无误后加 --apply 执行。")
        return 0
    n_arc, n_rows = store.apply_purge(archives, rows)
    n_derived = 0
    for path in derived:
        try:
            path.unlink(missing_ok=True)
            n_derived += 1
        except OSError:
            # 删不掉就报出来，不静默——留下的孤儿比没回滚更糟
            print(f"  [WARN] 删不掉: {path}")
    print(f"\n已删除：存档 {n_arc} 个，池行 {n_rows} 条，派生产物 {n_derived} 个。"
          f"建议接着跑 check-archives 看池与全库是否还自相矛盾。")
    if n_derived < len(derived):
        print(f"⚠️ 有 {len(derived) - n_derived} 个派生产物没删掉——"
              f"它们会留在训练集里，重建也救不回来（源存档已删）。")
    return 0


#: 存量 rationale 重生成前的**备份子目录**（INC46）。
#:
#: 必须是**子目录**而不是 ``output/pipeline/`` 下的同级文件：
#: ``assembler.schema.iter_samples`` 用 ``Path(root).glob("*.json")`` 收档，
#: 备份若与真档同级，重建 P2 时会把备份也当成一批样本切出来——
#: 批次数字翻倍，而两批内容一模一样，报表上看不出多了一份。
#: 放在子目录里，顶层 glob 天然拾不到。
BACKUP_DIRNAME = "_backup_pre_motivation"


def _regenerate_units(archive: Mapping[str, Any]) -> list[dict[str, Any]]:
    """一份 P1 存档 → 待重生成的**决策单元**列表。

    与 :func:`~trajectory_pipeline.assembler.schema.split_archive` 的切条
    口径**同源**：一个决策单元一条（搜索一条 + 每个站点一条）。
    刻意不从 assembler 里 import 一个切条函数——那里产出的是 ``Sample``
    （带 actions/observations 视图），而这里要的是**能写回原档的路径**
    （改 ``steps[i].rationale`` 与 unit 级 ``reflection``），
    两组东西的形状不同，合成一个只会让两边都别扭。

    每项：``{"label", "steps", "outcome", "unit", "write_reflection"}``。

    ``unit`` 是**单元本体**（搜索单元 = 存档顶层、站点单元 = ``visits[i]``），
    用来判它已经是哪一代口径（``reflection`` 键在不在，同
    :func:`~trajectory_pipeline.assembler.schema.rationale_era_of` 的判据）。
    """
    units: list[dict[str, Any]] = []

    def top_steps() -> list[dict[str, Any]]:
        return list(archive.get("steps") or [])

    if top_steps():
        units.append({
            "label": "search",
            "steps": top_steps(),
            "outcome": None,
            "unit": archive,
            "write_reflection": lambda payload, arc=archive: arc.__setitem__(
                "reflection", payload),
        })
    outcomes = list(archive.get("outcomes") or ())
    for i, visit in enumerate(archive.get("visits") or (), 1):
        vsteps = list(visit.get("steps") or [])
        if not vsteps:
            continue
        units.append({
            "label": f"site-{i}",
            "steps": vsteps,
            "outcome": _outcome_json_in(outcomes, visit),
            "unit": visit,
            "write_reflection": lambda payload, v=visit: v.__setitem__(
                "reflection", payload),
        })
    return units


def _step_written(step: Mapping[str, Any]) -> bool:
    """这一步现有 rationale 是不是**新口径下写成了**。

    ``status`` 是 ``WriteResult.to_json`` 的三态之一。缺键 / 不是 Mapping
    一律按「没写成」处理——重写它是安全的（旧档的 rationale 要么没写成，
    要么会被整段换掉，见 ``--only-old`` 的口径）。
    """
    payload = step.get("rationale")
    return (isinstance(payload, Mapping)
            and str(payload.get("status") or "") == "written")


def _step_native_think(step: Mapping[str, Any]) -> bool:
    """这一步的 rationale 是不是 **agent 的原生 think**（R0-3 的离线侧）。

    判据只认 ``reason``（与 ``actions.is_native_think`` 同一个字面值）。
    ``regenerate-rationales`` 直接改 JSON，绕过 ``StepLog.attach_rationale``
    的守卫——没有这一条，跑一次重生成就能把 agent 决策当时的证据换成
    另一个 LLM 事后配的理由，而命令本身零报错。
    """
    return is_native_think(step.get("rationale"))


def _pending_steps(unit: Mapping[str, Any], only_old: bool) -> list[Mapping[str, Any]]:
    """这个单元里**这一轮要重写**的步骤。

    ``only_old=False`` → 除原生 think 外全部（默认，兼容既有批次行为）。
    ``only_old=True`` → 旧口径单元整段重写；已跨代单元只补没写成的那几步
    （已有 ``written`` 的一个不动——省调用，也不会把好文本换成
    ``unavailable``）。

    ⚠️ **原生 think 永远不重写**（两种口径下都先剔除）：它是 agent 决策
    当时的证据，不是可再生的补记。``--only-old`` 的「已有 written 不动」
    只是顺手挡住了它；默认口径会整段重写，所以守卫必须显式写在这里。
    """
    steps = [s for s in unit["steps"] if not _step_native_think(s)]
    if not only_old:
        return steps
    if "reflection" not in unit["unit"]:
        return steps
    return [s for s in steps if not _step_written(s)]


def _needs_reflection(unit: Mapping[str, Any], only_old: bool) -> bool:
    """这一轮要不要（重）写 unit 级 reflection。

    已有 reflection 键的单元在 ``--only-old`` 下**不重掷**：它是已经写好的
    总结，补缺步骤不该顺带改结论；而旧口径单元根本没有那份总结。
    """
    if not only_old:
        return True
    return "reflection" not in unit["unit"]


def _outcome_json_in(outcomes: Sequence[Mapping[str, Any]],
                     visit: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """按 url 找站点单元的最终判定。**先候选 url、再落地 url。**

    与 :func:`~trajectory_pipeline.assembler.schema._outcome_for` 同款顺序
    （那里的长注释解释了为什么两个都要试）。这里**不 import** 那份实现：
    它返回 ``OutcomeRef``（P2 侧的建模），而这里要喂给 writer 的是
    P1 的原始 JSON——转一次再转回来只是多一次走样机会。
    """
    for want in (str(visit.get("url") or ""), str(visit.get("landed_url") or "")):
        if not want:
            continue
        for o in outcomes:
            if str(o.get("url") or "") == want:
                return o
    return None


def cmd_regenerate_rationales(args: argparse.Namespace) -> int:
    """存量 rationale 重生成（INC46：事后反思 → 动作前动机）。

    为什么要整批重生成而不是「新数据用新口径、老数据留着」：
    P2/P3 是**混批**训练的，一批事后反思混在一批动作前动机里，
    模型学到的是「有时可以未卜先知、有时不行」——那比全错更难发现，
    因为它在报表上表现为「分数略有下降」而不是「坏了一批」。

    规模账（2026-10-25 实测：63 档旧口径 = 467 step + 309 reflection ≈
    **776 次 LLM 调用**）是这条命令唯一的真实成本，所以默认口径是
    **先 ``--dry-run``**，整批时加 ``--only-old``（见下）。

    ⚠️ **写的是 ``select_archives`` 挑出来的那一份**（人工复核档优先）。
    ``build`` 读的也是同一份（``cmd_build`` 显式解析名单）——两条命令
    曾经各看各的：这条写复核档，build 读原档，于是**跑完重生成 P2 一个
    字节都不变**。

    失败纪律：**单步失败落 ``status="unavailable"`` 并继续，不中断整批**。
    一次后端抖动不该让 776 次调用里已经成功的 775 次作废，
    而缺的那些在 P2 侧会变成 ``rationale_missing``，本来就是可视的。

    ``--only-old``（**整批跑时该加**）的语义：

    - **还没有 unit 级 ``reflection``** 的单元（旧口径）→ 整段重写 +
      补 reflection；
    - **已有 reflection 但有步骤没写成** 的单元 → 只补那几步
      （已有 ``written`` 的一个不动），reflection 不重写；
    - 已完整跨代的单元 → **跳过**，一次调用都不花。

    没有它时，每个单元都整段重写——那会把上一轮已经写好的文本重新掷一遍
    骰子，一次后端抖动就能把好数据换成 ``unavailable``。
    """
    root = Path(args.out) if args.out else DEFAULT_ROOT
    writer, why = _make_rationale_writer()
    if writer is None and not args.dry_run:
        print(f"[FAIL] rationale writer 不可用（{why}）——"
              f"重生成需要 TRAJECTORY_LLM_* 环境变量配好的后端。"
              f"只想看规模就加 --dry-run")
        return 2

    archives = [(p, reviewed) for p, reviewed in select_archives(root)]
    if args.only:
        want = args.only if args.only.endswith(".json") else args.only + ".json"
        archives = [a for a in archives if a[0].name == want]
        if not archives:
            print(f"[FAIL] {root} 下没有 {want}")
            return 2

    if not archives:
        print(f"[FAIL] {root} 下没有可重生成的存档")
        return 2

    only_old = getattr(args, "only_old", False)

    if args.dry_run:
        n_steps = 0
        n_reflect = 0
        for path, _ in archives:
            try:
                arc = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                print(f"  {path.name}: 读不了（{exc}）——跳过")
                continue
            units = _regenerate_units(arc)
            s = sum(len(_pending_steps(u, only_old)) for u in units)
            # 「要重写几次 reflection」= 需要整段重写（旧口径）的单元数；
            # 补缺步骤的单元只补步骤，不重掷那份已经写好的总结。
            r = sum(1 for u in units if _needs_reflection(u, only_old))
            if s or r:
                n_steps += s
                n_reflect += r
                print(f"  {path.name}: {len(units)} 单元中待写 {s} 步 / "
                      f"{r} 条 reflection")
        print(f"\n[DRY-RUN] 将重写 {n_steps} 条 rationale + {n_reflect} 条 "
              f"reflection ≈ {n_steps + n_reflect} 次 LLM 调用。"
              f"未写盘、未备份。")
        return 0

    store = P1Archive(root)
    backup_dir = root / BACKUP_DIRNAME
    total_written = 0
    total_unavailable = 0

    for path, _reviewed in archives:
        try:
            arc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"  {path.name}: 读不了（{exc}）——跳过，原档未动")
            continue
        if not isinstance(arc, dict):
            print(f"  {path.name}: 顶层不是 JSON 对象——跳过，原档未动")
            continue

        units = _regenerate_units(arc)
        if not units:
            print(f"  {path.name}: 0 单元（没有 steps）——跳过，原档未动")
            continue

        # `--only-old`：已完整跨代的单元一个字节都不动。
        todo = [
            u for u in units
            if _pending_steps(u, only_old) or _needs_reflection(u, only_old)
        ]
        if not todo:
            print(f"  {path.name}: 已是动作前动机口径，跳过（未写盘、未备份）")
            continue
        units = todo

        # 备份**首次写回前**做一次。已存在即跳过：重跑这条命令
        # （补跑失败的那几步）不该把上一轮的结果覆盖成「改之前的原始档」
        # ——那会让已经重生成的几百条退回成事后反思。
        backup = backup_dir / path.name
        if not backup.exists():
            backup_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, backup)

        written = 0
        unavailable = 0
        for unit in units:
            steps = unit["steps"]
            pending = set(id(s) for s in _pending_steps(unit, only_old))
            for index, step in enumerate(steps):
                if id(step) not in pending:
                    continue
                try:
                    payload = writer(
                        action=step.get("action") or {},
                        user_prompt=str(arc.get("user_prompt") or ""),
                        target_title=str(arc.get("title") or ""),
                        history=[
                            (s.get("action") or {}, s.get("observation"))
                            for s in steps[:index]
                        ],
                    )
                except Exception as exc:  # noqa: BLE001 — 见函数 docstring
                    payload = {
                        "status": "unavailable",
                        "rationale": None,
                        "reason": f"{type(exc).__name__}: {exc}",
                        "degraded": [],
                    }
                step["rationale"] = payload
                if payload.get("status") == "written":
                    written += 1
                else:
                    unavailable += 1
            reflector = getattr(writer, "reflect", None)
            if reflector is not None and _needs_reflection(unit, only_old):
                try:
                    unit["write_reflection"](reflector(
                        user_prompt=str(arc.get("user_prompt") or ""),
                        target_title=str(arc.get("title") or ""),
                        history=[
                            (s.get("action") or {}, s.get("observation"))
                            for s in steps
                        ],
                        outcome=unit["outcome"],
                    ))
                except Exception as exc:  # noqa: BLE001 — 同上
                    unit["write_reflection"]({
                        "status": "unavailable",
                        "rationale": None,
                        "reason": f"{type(exc).__name__}: {exc}",
                        "degraded": [],
                    })

        # 原子写回：与 P1Archive 落盘同款（``.tmp`` + ``os.replace``）。
        # 刻意**复用** store 的私有方法而不是在这里再写一遍——
        # 「原子写」有两份实现时，改了一份忘了另一份，后果是某条路径
        # 上留下半截 JSON，而那正好是批跑到一半崩掉的场景。
        store._write_text(path, json.dumps(arc, ensure_ascii=False, indent=2))
        total_written += written
        total_unavailable += unavailable
        print(f"  {path.name}: written={written} unavailable={unavailable}")

    print(f"\n完成：{len(archives)} 档，written={total_written} "
          f"unavailable={total_unavailable}。原档已备份到 {backup_dir}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    root = Path(args.out) if args.out else DEFAULT_ROOT
    # 只认真存档（同目录的探针取证不参与），人工复核档取代原档。
    # 分母错的报表比没有报表更坏，理由见 archive.select_archives。
    picked = P1Archive(root).select_archives()
    if not picked:
        print(f"{root} 下没有 P1 存档")
        return 0
    files = [p for p, _reviewed in picked]
    reviewed_n = sum(1 for _p, rev in picked if rev)
    counts: Counter = Counter()
    missing: Counter = Counter()
    blocked: Counter = Counter()
    filters: Counter = Counter()
    legacy_recomputed: list[str] = []
    outcomes: list[Mapping[str, Any]] = []
    total_sites = 0
    usable = 0
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            print(f"[skip] {f.name} 不是合法 JSON")
            continue
        total_sites += data.get("ledger", {}).get("total_sites", 0)
        counts.update(data.get("ledger", {}).get("by_branch", {}))
        for b in data.get("ledger", {}).get("missing_branches", []):
            missing[b] += 1
        outcomes.extend(o for o in (data.get("outcomes") or []) if isinstance(o, Mapping))
        reason = str(data.get("search_blocked") or "")
        recomputed = False
        if "search_blocked" not in data:
            # 存量存档（该字段引入之前跑的）：从存档里的观察**确定性重算**。
            #
            # 不重算的话，这些存档会被算成「可跑」——而其中被验证码页拦下的
            # 恰恰是最不该被算作可跑的。与 provenance 那条同款：**缺字段 ≠ 空值**。
            # 判定用的是同一个 :func:`detect_block`，不是第二套逻辑。
            #
            # 正文取 ``body_text``（全文）优先、``body_preview`` 兜底：
            # 限流词（"访问过于频繁"）完全可能落在摘要之外，用摘要判会漏，
            # 而漏掉的结果是「被拦的存档被算成可跑」。``body_preview`` 分支
            # 服务的是摘要时代落的老存档——那些存档本来就只剩摘要可用。
            o = data.get("search_observation") or {}
            reason = detect_block(
                str(o.get("url") or ""), str(o.get("page_title") or ""),
                str(o.get("body_text") or o.get("body_preview") or ""),
            )
            recomputed = bool(reason)
        if reason:
            blocked[reason] += 1
            if recomputed:
                legacy_recomputed.append(f.name)
        else:
            usable += 1
        filters.update(data.get("candidate_filter") or {})

    head = f"存档 {len(files)} 个，站点合计 {total_sites}"
    print(head + (f"（其中 {reviewed_n} 个已过人工复核）" if reviewed_n else ""))

    # 被反爬拦掉的**必须排在分支分布之前**。理由：它是运行级的，
    # 一次拦截会让后面所有分支分布都偏小，先看分支会被带着往下读。
    if blocked:
        print(f"\n⚠️ 被反爬拦截 {sum(blocked.values())}/{len(files)} 个存档"
              f"（可跑 {usable} 个）：{dict(blocked)}")
        print("   这些 task **一次搜索都没搜成**，它们的分支分布不参与下面的统计。")
        print("   处置：加请求间隔，或换引擎（--engine bing）。")
        print("   **不要**把它们当成「素材质量差」——那是两回事。")
        if legacy_recomputed:
            print(f"   （其中 {len(legacy_recomputed)} 个是**存量存档重算**得出——"
                  f"该字段引入之前跑的批次：{legacy_recomputed[:4]}"
                  f"{'…' if len(legacy_recomputed) > 4 else ''}）")
    elif usable:
        print(f"  无反爬拦截（{usable}/{len(files)} 个可跑）")

    if filters:
        top = ", ".join(f"{k}={v}" for k, v in filters.most_common(8))
        print(f"\n候选过滤合计：{top}")

    print("\n分支分布:")
    for b, n in counts.most_common():
        print(f"  {b:28s} {n}")
    absent = sorted(questions.all_branches() - set(counts))
    if absent:
        print(f"\n**全程未出现的分支（{len(absent)}）**: {absent}")
        print("   这些不是「样本少」，是「这条路径没接上」——先查控制流。")

    _print_domain_reach(outcomes)
    return 0


#: 「零成功域名」进候选黑名单的最低访问次数。
#:
#: 1 次访问 1 次失败说明不了任何问题——可能是这个片没有、可能是这一次
#: 网络抖动。低于这个数就报出来，只会让黑名单里塞满一次性噪音。
_ZERO_SUCCESS_MIN_VISITS = 2


def _site_domain(url: str) -> str:
    """存档里一条 outcome 的站点域名。

    **只剥 ``www.``，不做 eTLD+1 归并**：``v.youku.com`` 与 ``www.youku.com``
    在反检测这件事上是**两个不同的入口**（跳转链、指纹、TLS 都不一样），
    归并掉就看不见「一个入口通一个不通」这种最该看到的信号。
    真要归并得用公共后缀表，离线环境没有，而两段式启发式会在
    ``.com.cn`` / ``.co.uk`` 上错切——错切出来的域名分布是**假的**。
    """
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _blocked_note(bucket: Counter) -> str:
    """「拦 N」只在真有拦截时出现。

    零拦截时**不打印**而不是打印「拦 0」：这行是人读的，也是历史对比的
    锚；多一列零会把「这一批没被拦过」与「这一版才开始记拦截」混成
    同一种样子，而后者正是跨批次比较时要警惕的边界。
    """
    return f" · 拦 {bucket['blocked']}" if bucket["blocked"] else ""


def _print_domain_reach(outcomes: list[Mapping[str, Any]]) -> None:
    """成功站点域名分布——**D7 验收项**（设计方案里标 ❌ 未做的那条）。

    它回答的是一个别处问不出来的问题：**obscura 的反检测实际通过率是多少**。
    分支分布答不了——``unresolved`` 有九成是「页面拿到了但判不出播放器」，
    那既可能是被拦了，也可能是页面本身没播放器，两者在那一列里长一样。

    成功还要按来源拆开报，因为「规则版找到了播放页」和「人工看完截图
    确认这站能看」是**两回事**：规则版只认 ``<video>`` 标签，真实视频站
    几乎全是 JS/canvas 播放器，W1 的一条都不该由它判成功。合成一个
    「成功 N」会把这两件事一起说出去，而结论只站得住其中一种。

    分类**从 ``branch`` 现算**，不读存档里那份冗余的 ``is_negative_sample``：
    它是 ``branch`` 的纯函数（见
    :attr:`~trajectory_pipeline.executor.branches.SiteOutcome.is_negative_sample`），
    而 ``branch not in NON_SAMPLE_BRANCHES`` 这条规则必须与负样本池
    （:meth:`~trajectory_pipeline.executor.archive.P1Archive._append_negatives`）
    **完全一致**——报表说「负」而池里没有、或反过来，两边一比就发现是口径分叉。
    老存档缺这个字段时，读它会把真负样本静默掉进「未判」桶。

    2026-10-26（R1）多出**第四列「拦」**：``blocked`` 是采集侧账，出池
    但仍是本报表的主指标——一格「拦」就是一次「这次没进去」，
    它计数的时候恰恰**不**该被读成负样本。
    """
    print("\n== 成功站点域名分布（D7 验收：反检测实际通过率）==")
    stats: dict[str, Counter] = {}
    by_source: Counter = Counter()
    fallback_success = 0
    for o in outcomes:
        domain = _site_domain(str(o.get("url") or ""))
        if not domain:
            continue
        bucket = stats.setdefault(domain, Counter())
        bucket["visited"] += 1
        branch = o.get("branch")
        if branch is None:
            bucket["success"] += 1
            source = str(o.get("source") or "")
            by_source[source or "?"] += 1
            if o.get("fallback_used"):
                fallback_success += 1
        elif branch in COLLECTION_SIDE_BRANCHES:
            # blocked：**采集侧账**——这次没进去，不是「这站看不了」。
            # 本报表问的正是「反检测实际通过率」，它是最相关的那一列，
            # 所以**单独一列**而不是并进「负」：并进去之后「负 +1」既可能是
            # 「这片不在这个站」也可能是「我们被拦了」，而这把尺子当场失效。
            bucket["blocked"] += 1
        elif branch not in NON_SAMPLE_BRANCHES:
            bucket["negative"] += 1
        else:
            # unresolved / trailer_suspect：判不出来，**不是负样本**。
            bucket["unresolved"] += 1

    if not stats:
        print("  存档里没有 outcomes——先跑 run（不是 review 那步的产物）。")
        return

    visited = sum(b["visited"] for b in stats.values())
    success = sum(b["success"] for b in stats.values())
    rate = success / max(1, visited)
    print(f"  访问 {visited} 站 / 成功 {success} 站（{rate:.1%}），"
          f"落在 {len(stats)} 个域名上")

    winners = sorted(((d, b) for d, b in stats.items() if b["success"]),
                     key=lambda kv: (-kv[1]["success"], kv[0]))
    for domain, b in winners:
        print(f"    {domain:32s} 成功 {b['success']} / 访问 {b['visited']}"
              f"    负 {b['negative']}{_blocked_note(b)}"
              f" · 未判 {b['unresolved']}")

    if not winners:
        print("    **本批零成功**。规则版只认 <video>/<audio>，真实视频站"
              "（JS/canvas/iframe 播放器）一条都判不出来，这是设计上的预期。")
        print("    W1 正样本走人工复核：review --write → 人工填 verdict → "
              "review --verdicts … --apply，然后重跑本命令。")

    src = " / ".join(f"{k} {v}" for k, v in by_source.most_common())
    print(f"  成功来源：{src or '（无）'}"
          + (f"，其中走 fallback {fallback_success}" if fallback_success else ""))
    if fallback_success:
        print(f"    ⚠️ {fallback_success}/{success} 成功是 **fallback** 判出来的，"
              "不是语义判定。")
        print("       存在性 ≠ 能正常播放，也 ≠ 播的是这部片子——"
              "正样本基线被它抬高，成功率会虚高。")

    dead = sorted(((d, b) for d, b in stats.items()
                   if not b["success"] and b["visited"] >= _ZERO_SUCCESS_MIN_VISITS
                   # **只被拦过的域名不进黑名单候选**（2026-10-26 R1）：
                   # 一条 blocked 对「这站有没有这片」零信息（同指纹同日
                   # 6/10 可达），拉黑它等于把采集失败写成站点黑名单。
                   and b["visited"] > b["blocked"]),
                  key=lambda kv: (-kv[1]["visited"], kv[0]))
    if dead:
        # 带上 负/拦/未判 拆分，不只是访问数。**零成功是 W1 的常态**，
        # 而「零成功」有三种成因——全是真负样本（这站没这部片）、
        # 全是被拦（我们没进去）、全是 unresolved（页面拿到了但判不出
        # 播放器）——处置完全相反：前者该拉黑，中者该换出口/慢一点再来，
        # 后者该换感知层。只报访问数会把它们混成一条。
        detail = " · ".join(
            f"{d} {b['visited']}（负 {b['negative']}{_blocked_note(b)}"
            f" · 未判 {b['unresolved']}）"
            for d, b in dead)
        print(f"  零成功域名（累计访问 ≥2，可进候选黑名单）：{detail}")
        print("    注意：这是**候选**不是判决——同站不同片结果可能不同，"
              "拉黑前先看 negative.jsonl 里那几条的证据。")


#: ``--headful`` 作废的说明（2026-10-26）。camofox 的浏览器由**上游 REST
#: 服务**持有，本仓库只发 MCP 调用——「有头/无头」是上游的事，本仓库
#: **没有这个开关**。老脚本里还写着它，所以留着这个 flag 并让它**当场报错**。
_HEADFUL_RETIRED_HINT = (
    "--headful 已作废：camofox 的浏览器由上游 REST 服务持有，"
    "有头/无头不由本仓库决定（2026-10-26 执行层换成 camofox-browser 的 MCP）。"
    "要改上游的浏览器模式，请改 camofox-browser 自己的配置。"
)


def _add_retired_headful(parser: argparse.ArgumentParser) -> None:
    """挂一个**已作废**的 ``--headful``。

    为什么留着一个不生效的开关：老脚本里还写着它。

    - **删掉**：argparse 报 ``unrecognized arguments: --headful``——读不出
      「为什么」，用户多半会以为装错了版本；
    - **留着不报错**：更糟——那正是「配错了与配对了产出同一份数据」，
      而症状在报告上看不出任何异常。

    所以留着 + 传了就**当场报错**（:func:`main` 里统一查）。
    """
    parser.add_argument(
        "--headful", action="store_true",
        help=f"[已作废] {_HEADFUL_RETIRED_HINT}",
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="trajectory_pipeline.executor.cli")
    sub = p.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="跑一个 task 并落 P1")
    run.add_argument("--task-id", default="T001")
    run.add_argument("--title", action="append",
                     help="作品名，可重复。**不给即报错**——task-id 是编号不是片名，"
                          "拿它顶替会搜到编号里的词并产出整批假负样本")
    run.add_argument("--user-prompt", default="",
                     help="用户开口的那句原话（P2 六件套第 ③ 件）。"
                          "**agent 模式下不给即报错**（H-57）——手工路径没有 "
                          "persona 渲染的提问，空 user_prompt 的轨迹不进训练集；"
                          "正常走 gen 出的计划，这里只给调试/单测用。"
                          "⚠️ 不拿 --title 顶替：那句是用户没说过的话")
    run.add_argument("--engine", default=search_step.DEFAULT_ENGINE)
    run.add_argument("--max-candidates", type=int, default=20)
    run.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    run.add_argument("--stop-after-success", type=int, default=1,
                     help="成功 N 个候选即停。默认 1（拿到一个成功就不必跑满）；"
                          "0 = 跑满候选（需要全量站点分布时用）")
    run.add_argument("--max-per-host", type=int, default=1,
                     help="同一**落地 host** 最多访问几个候选。默认 1；"
                          "0 = 不限。按落地 URL 计——百度密文中转链接的目标 "
                          "host 只有进站后才知道")
    run.add_argument("--per-site-timeout", type=_positive_float, default=None,
                     help="单站超时（秒）。**它落进 run_config**——"
                          "B-4（异常处置）唯一的时限判据，不落盘等于没有判据。"
                          "缺省 510（按默认 22 步 × 17.8s 并留余量）；"
                          "撞顶会记成 unresolved。必须是正数：0 或负数没有"
                          "业务含义，放行会产出一批「立刻超时、看起来正常的空批」")
    # ── 发现链路径（2026-10-16 路径 B/C）──────────────────────────
    run.add_argument("--discovery-path", default="direct",
                     choices=DISCOVERY_PATHS,
                     help="发现链路径：direct（A，直搜，默认，与现状完全一致）/ "
                          "aggregator（B，聚合站发现）/ article（C，文章引荐）。"
                          "单路径 per run，批次按 run_config.discovery_path 归因")
    run.add_argument("--max-intermediates", type=int, default=3,
                     help="B/C 路径访问的中间页数上限。截断保序——只记警告不中断，"
                          "是预算控制不是语义筛选")
    run.add_argument("--max-steps", type=int, default=None,
                     help="agent 单站点内的动作步数预算。**缺省 = AgentBudget 默认 22**。"
                          "`llm_calls` 按 max_steps × 1.5 联动；显式调大步数时"
                          "必须同步调整 --per-site-timeout，避免超时提前收口")
    run.add_argument("--max-referral-links", type=int, default=5,
                     help="每个中间页校验的外链数上限")
    run.add_argument("--driver", choices=SUPPORTED_KINDS, default=DEFAULT_KIND,
                     help="执行层实现（P5 双跑用）。默认值与 driver_factory 的 "
                          "DEFAULT_KIND 同源——切换生产链只改那一处。"
                          "obscura 整批一条 MCP 连接，camofox 一个 Run 一次 "
                          "launch。注意：两种实现落出的存档**不是同一口径**"
                          "（元素键名与词表都随面变），不能混池")
    _add_retired_headful(run)
    run.add_argument("--element-basis", action="store_true",
                     help="采**跨面可比的元素账目**（设计方案 04 §4.9.6）："
                          "同一段 JS + 同一把尺子在两个浏览器上各跑一次，"
                          "落进存档的 element_basis 列（shared/face 两本账）。"
                          "**默认关**——多一次 evaluate 往返，是测量仪器不是"
                          "生产链必需项。开它是为了让判据②③的数**可比**，"
                          "不是改 elements_total 的语义")
    run.add_argument("--log-level", choices=("debug", "info", "warning", "error"),
                     default="info",
                     help="发现链运行日志级别（orchestrator 关键节点实时输出到"
                          "stderr；默认 info。warning 可只看告警，debug 留给"
                          "深挖）")
    run.add_argument("--out", default=None, help="P1 输出目录")
    run.add_argument("--perceptor", choices=("rule", "llm", "auto"), default=None,
                     help="感知实现。默认读 TRAJECTORY_PERCEPTOR，再默认 auto"
                          "（配了 LLM 后端就用 LLM 版，否则规则版）")
    # 执行器模式（A3-1 转正）：choices 用封闭集本身——多一个值就要改
    # mode.py，「参数集」与「取值集」两个产地的事不干。缺省 None = 读
    # 环境变量 fallback，再不济默认 scripted（RunConfig 的第一纪律：
    # 默认值不改变现状）。
    run.add_argument("--executor-mode", choices=EXECUTOR_MODES, default=None,
                     help="执行器模式：scripted=固定序列，agent=站内自主"
                          "导航（需配齐 TRAJECTORY_LLM_*，缺件报错不静默"
                          "退回 scripted）。缺省读 TRAJECTORY_EXECUTOR_MODE，"
                          "再缺省 scripted")
    # ── 计划路径（模块 1 → 执行端）──────────────────────────────
    run.add_argument("--plan", default=None,
                     help="消费 gen --out 的执行计划 JSON（与 --title 互斥）")
    run.add_argument("--limit", type=int, default=0, help="只跑前 N 条；0 = 全部")
    run.add_argument("--include-unrewritten", action="store_true",
                     help="连归一退回骨架原文的样本一起跑"
                          "（默认跳过：persona 未生效，对 persona 切片无价值）")
    run.add_argument("--dry-run", action="store_true",
                     help="只读计划并打印，不连浏览器、不落盘")
    run.set_defaults(func=cmd_run)

    gen = sub.add_parser("gen", help="模块 1 采样：骨架 × persona → 执行计划（不联网）")
    gen.add_argument("-n", type=int, default=20, help="采样条数")
    gen.add_argument("--seed", type=int, default=0)
    gen.add_argument("--library", default=str(
        Path(__file__).resolve().parents[1] / "taskgen" / "persona" / "library.yaml"))
    gen.add_argument("--tasks", default=str(
        Path(__file__).resolve().parents[1] / "taskgen" / "data" / "tasks.yaml"))
    gen.add_argument("--strata", action="append",
                     help="分层维度，可重复。默认 genre、popularity、persona_presence")
    gen.add_argument("--all-modes", action="store_true",
                     help="也采聚合和未知片名骨架（任务交付待复核）")
    gen.add_argument("--show", type=int, default=5, help="打印前 N 条样例")
    gen.add_argument("--out", default=None, help="计划落盘路径（JSON）")
    gen.set_defaults(func=cmd_gen)

    chk_p = sub.add_parser("check-persona", help="画像覆盖度 + 判分保真探针体检（不联网）")
    chk_p.add_argument("--library", default=str(
        Path(__file__).resolve().parents[1] / "taskgen" / "persona" / "library.yaml"))
    chk_p.add_argument("--tasks", default=str(
        Path(__file__).resolve().parents[1] / "taskgen" / "data" / "tasks.yaml"))
    chk_p.add_argument("--probe-limit", type=int, default=40,
                       help="探针抽多少个骨架")
    chk_p.set_defaults(func=cmd_check_persona)

    rev = sub.add_parser("review", help="导出人工复核队列（W1 正样本来源）")
    rev.add_argument("--out", default=None, help="P1 存档目录")
    rev.add_argument("--write", default=None, help="复核队列 jsonl 落盘路径")
    rev.add_argument("--verdicts", default=None,
                     help="人工裁定 jsonl（--apply 时读）。**读的是裁定档**"
                          "（`*.verdicts.jsonl`）——给队列路径时，同目录已有"
                          "裁定档就自动切过去（队列会被 --write 覆盖）")
    rev.add_argument("--apply", action="store_true", help="把裁定回填进 P1")
    rev.add_argument("--only", nargs="+", default=None,
                     help="只回填点名的存档（文件名，可带 .json）——"
                          "**裁第二轮必须用它**：不加时整目录都会被重算，"
                          "已有复核档会被原档内容覆盖")
    rev.add_argument("--show", type=int, default=0, help="打印前 N 条详情")
    rev.set_defaults(func=cmd_review)

    rq = sub.add_parser(
        "review-queue",
        help="改复核队列工作稿：按形态预填 / 同 URL 裁定收敛（**不动 P1**）")
    rq.add_argument("queue", help="review --write 导出的 jsonl")
    rq.add_argument("--prefill", action="store_true",
                    help="门户站→not_play_site；零元素→need_browser（**只填空行**）")
    rq.add_argument("--settle", action="store_true",
                    help="同 URL 收敛成一个裁定，「没证据」档让位于结论档")
    rq.set_defaults(func=cmd_review_queue)

    dg = sub.add_parser(
        "downgrade", help="取证后把判定不成立的 outcome 降为 unresolved（**默认 dry-run**）")
    dg.add_argument("--out", default=None, help="P1 存档目录（默认 output/pipeline）")
    dg.add_argument("--url", nargs="+", default=None,
                    help="按 URL 片段挑（**不要**与 --evidence 同用）")
    dg.add_argument("--evidence", nargs="+", default=None,
                    help="按**原始判定正文**是否命中正则来挑（只看第一段）")
    dg.add_argument("--branch", nargs="+", default=None,
                    help="限定分支（不受理 unresolved）")
    dg.add_argument("--reason", default=None, help="降级理由，**必填**，原样进 evidence")
    dg.add_argument("--apply", action="store_true", help="落盘（默认只报清单）")
    dg.set_defaults(func=cmd_downgrade)

    sl = sub.add_parser(
        "sync-labels",
        help="把存档里没跟上分支的标签改对（**默认 dry-run**）")
    sl.add_argument("--out", default=None, help="P1 存档目录（默认 output/pipeline）")
    sl.add_argument("--apply", action="store_true", help="落盘（默认只报清单）")
    sl.set_defaults(func=cmd_sync_labels)

    rl = sub.add_parser(
        "relabel",
        help="把「标签错了但仍是负样本」的记录改分支（**默认 dry-run**）")
    rl.add_argument("--to", required=True,
                    help="目标分支。**必须仍是真负样本**"
                         "（unresolved / trailer_suspect / player_unverified "
                         "这类反思档不是负样本，走 cli review --apply）")
    rl.add_argument("--out", default=None, help="P1 存档目录（默认 output/pipeline）")
    rl.add_argument("--url", nargs="+", default=None,
                    help="按 URL 片段挑（多片段 **OR**）")
    rl.add_argument("--branch", nargs="+", default=None,
                    help="按**当前**分支挑（多名 **OR**）")
    rl.add_argument("--evidence", nargs="+", default=None,
                    help="按**原始判定正文**是否命中正则来挑（只看第一段）")
    rl.add_argument("--reason", default=None,
                    help="改判理由，**必填**，原样进 evidence")
    rl.add_argument("--apply", action="store_true", help="落盘（默认只报清单）")
    rl.set_defaults(func=cmd_relabel)

    pdr = sub.add_parser(
        "pool-drop",
        help="撤掉负样本池里的行（**默认 dry-run**；只动池，不动存档）")
    pdr.add_argument("--out", default=None, help="P1 存档目录（默认 output/pipeline）")
    pdr.add_argument("--url", nargs="+", default=None,
                     help="按 URL 片段挑（多片段 **OR**）")
    pdr.add_argument("--task-id", default=None,
                     help="限定 task_id（与 --url 同为 **AND**）")
    pdr.add_argument("--branch", default=None,
                     help="限定分支（与上面同为 **AND**）")
    pdr.add_argument("--reason", default=None,
                     help="撤行理由，**必填**，进 pool_dropped.jsonl 审计日志")
    pdr.add_argument("--apply", action="store_true", help="落盘（默认只报清单）")
    pdr.set_defaults(func=cmd_pool_drop)

    pda = sub.add_parser(
        "pool-add",
        help="把「该进池但还没进池」的真负样本并进池（**默认 dry-run**；只动池，不动存档）")
    pda.add_argument("--out", default=None, help="P1 存档目录（默认 output/pipeline）")
    pda.add_argument("--apply", action="store_true", help="落盘（默认只报清单）")
    pda.set_defaults(func=cmd_pool_add)

    chk = sub.add_parser("check", help="查能力，不跑任务")
    chk.add_argument("--probe-url", default="https://example.com/")
    chk.add_argument(
        "--driver", choices=SUPPORTED_KINDS, default=DEFAULT_KIND,
        help="探哪条执行层。**缺省 = DEFAULT_KIND（camofox，生产面）**——"
             "自检默认探的必须是**生产面**：探的不是生产面，读数就不能外推"
             "（与「工具声明按面取」同一条纪律）。"
             "obscura 要显式点名（回溯路径，需 OBSCURA_EXE）")
    chk.add_argument(
        "--action-smoke", action="store_true",
        help="（仅 --driver camofox）动作面冒烟：点一次枚举出来的元素并打印账目。"
             "P2 的验收判据「动作可用」只有真浏览器能证明——单测用的是假 page。"
             "会改变页面状态（可能导航），故默认关",
    )
    _add_retired_headful(chk)
    chk.add_argument(
        "--element-basis", action="store_true",
        help="采**跨面可比的元素账目**（设计方案 04 §4.9.6）并打印两本账。"
             "默认关——它是测量仪器，不是生产链必需项",
    )
    chk.set_defaults(func=cmd_check)

    prb = sub.add_parser(
        "probe", help="取证探针：开浏览器看现场事实，用于分清存档里两边矛盾的证据")
    prb.add_argument("url", nargs="*", help="要探的 URL")
    prb.add_argument("--from-archive", default=None,
                     help="P1 存档目录：从该目录待复核项里取 URL（不用手打）")
    prb.add_argument("--limit", type=int, default=None, help="--from-archive 时取前 N 个")
    prb.add_argument("--preview", type=int, default=400, help="打印正文前 N 字")
    prb.add_argument("--driver", choices=SUPPORTED_KINDS, default=DEFAULT_KIND,
                     help="执行层实现；默认 = DEFAULT_KIND（camofox）。"
                          "**探针要跑在生产面上**——跑的浏览器不是生产面，"
                          "现场事实就不能外推到生产批次。"
                          "obscura 需 OBSCURA_EXE 环境变量。")
    _add_retired_headful(prb)
    prb.set_defaults(func=cmd_probe)

    # 2026-10-12 增量十三配套：阶段 1 新分支 ground-truth 验证工具。
    # 接受 URL 列表（每行一个），跳过搜索引擎、直接逐站 visit。
    # 与 ``probe`` 是两种不同工具：probe 看不结论、proberun 走完 visit。
    prn = sub.add_parser(
        "proberun",
        help="阶段 1 新分支验证：直接对一组 URL 走完整 visit（绕开搜索引擎，**不入主链**）",
    )
    prn.add_argument("--from-urls", default=None, metavar="PATH",
                     help="每行一个 URL 的文本文件；# 开头的行视为注释")
    prn.add_argument("--task-id", default="P001",
                     help="归档用 task_id；每个 URL 一个独立 run_id")
    prn.add_argument("--title", default=None,
                     help="目标片名（构造注入给 perceptor；**必填**）")
    prn.add_argument("--engine", default=search_step.DEFAULT_ENGINE,
                     help="仅作 RunConfig 留痕；不实际驱动搜索引擎")
    prn.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    prn.add_argument("--perceptor", choices=("rule", "llm", "auto"), default=None,
                     help="感知层选择；与 cli run 一致")
    prn.add_argument("--out", default=None, help="P1 输出目录")
    prn.add_argument("--driver", choices=SUPPORTED_KINDS, default=DEFAULT_KIND,
                     help="执行层实现；默认 = DEFAULT_KIND（camofox）。"
                          "obscura 需 OBSCURA_EXE 环境变量。")
    _add_retired_headful(prn)
    prn.set_defaults(func=cmd_proberun)

    # 2026-10-12 增量十八配套：阶段 4 L0 静态可达性探测。HTTP 层，
    # 无浏览器，与 proberun 并列的离线验证工具；产物进 staticprobe/
    # 子目录隔离。
    stp = sub.add_parser(
        "staticprobe",
        help="L0 静态可达性探测（HTTP 层，无浏览器，**不入主链**）",
    )
    stp.add_argument("--from-urls", default=None, metavar="PATH",
                     help="每行一个 URL 的文本文件；# 开头的行视为注释")
    stp.add_argument("--task-id", default="P018",
                     help="归档用 task_id；每个 URL 一个独立 run_id")
    stp.add_argument("--title", default=None,
                     help="任务名（留痕用；不参与探测逻辑；**必填**）")
    stp.add_argument("--timeout", type=float, default=10.0,
                     help="单 URL 探测超时（秒）；默认 10")
    stp.add_argument("--out", default=None, help="输出目录")
    stp.set_defaults(func=cmd_staticprobe)

    # 2026-10-13 增量二十二配套：阶段 4 L1 媒体解析（HTTP 拉页 + ffprobe
    # 直连）。无浏览器，与 ``staticprobe`` 配对；产物进 ``mediaprobe/``
    # 子目录隔离。
    mdp = sub.add_parser(
        "mediaprobe",
        help="L1 媒体解析（HTTP 拉页 + ffprobe 直连，无浏览器，**不入主链**）",
    )
    mdp.add_argument("--from-urls", default=None, metavar="PATH",
                     help="每行一个 URL 的文本文件；# 开头的行视为注释")
    mdp.add_argument("--task-id", default="P022",
                     help="归档用 task_id；每个 URL 一个独立 run_id")
    mdp.add_argument("--title", default=None,
                     help="任务名（留痕用；不参与探测逻辑；**必填**）")
    mdp.add_argument("--timeout", type=float, default=10.0,
                     help="单 URL 拉页超时（秒）；默认 10")
    mdp.add_argument("--out", default=None, help="输出目录")
    mdp.set_defaults(func=cmd_mediaprobe)

    # 2026-10-13 增量二十三配套：阶段 4 L2 浏览器媒体探针（PageDriver 协议）。
    # 与 mediaprobe / staticprobe 配对——三个都是不入主链的离线验证工具。
    # 默认 --driver fake 不打开真浏览器；要真验 partial_free 形态需接
    # obscura driver（L4/L5 串接时一并做）。产物进 mediabrowse/ 子目录隔离。
    mbb = sub.add_parser(
        "mediabrowse",
        help=(
            "L2 浏览器媒体探针（JS-aware，PageDriver 协议，"
            "**不入主链**）"
        ),
    )
    mbb.add_argument("--from-urls", default=None, metavar="PATH",
                     help="每行一个 URL 的文本文件；# 开头的行视为注释")
    mbb.add_argument("--task-id", default="P023",
                     help="归档用 task_id；每个 URL 一个独立 run_id")
    mbb.add_argument("--title", default=None,
                     help="任务名（留痕用；不参与探测逻辑；**必填**）")
    mbb.add_argument("--timeout", type=float, default=15.0,
                     help="单 URL 浏览器探针超时（秒）；默认 15")
    mbb.add_argument("--wait-s", type=float, default=2.0,
                     help="L2 两次 currentTime 采样间隔（秒）；默认 2")
    mbb.add_argument("--driver", choices=("fake", "obscura", "camofox"), default="fake",
                     help="PageDriver 选择；默认 fake 不联网（in-process mock，"
                          "FastPageDriver 鸭子兼容 L4 evaluate+snapshot），"
                          "obscura 真驱动经 stdio MCP 起 V8 isolate；"
                          "需 OBSCURA_EXE 环境变量指二进制位置。"
                          "camofox 是**生产面**（2026-10-26 owner 裁定）——"
                          "L2 要在生产面上采两次 currentTime 判「真推进」，"
                          "探针跑的浏览器不是生产面，结论就不能外推。"
                          " 增量二十四/二十五/二十九已打通 L0→L1→L2→L4→L3→L5 全链路"
                          "（obscura SSRF guard 拦截 127.0.0.1，需公开 URL）。")
    _add_retired_headful(mbb)
    mbb.add_argument("--out", default=None, help="输出目录")
    # 2026-10-13 增量二十八：L1 ffprobe 真接入的开关与超时。
    # --no-l1 关闭 ffprobe 层（缺 ffprobe 二进制或调试时用）；
    # --l1-timeout 控制 L1 整层（HTTP GET 来源页 + iframe 1 跳 + ffprobe 子进程并发）总超时。
    mbb.add_argument("--no-l1", action="store_true",
                     help="关闭 L1 ffprobe 媒体解析（默认开启；缺 ffprobe 时降级跳过）")
    mbb.add_argument("--l1-timeout", type=float, default=10.0,
                     help="L1 单 URL 总超时（秒）；默认 10")
    # 2026-10-13 增量三十四：L4 reviewer 选择（heuristic / multim）。
    # 默认 heuristic——不设 key 时走 multim 也只会降级 heuristic，没有收益。
    # multim 通道需要 OPENAI_API_KEY / ANTHROPIC_API_KEY 环境变量；
    # 无 key 时 :class:`MultimVLMReviewer` 自动降级到 :class:`HeuristicVLMReviewer`
    # 并打 source="multim_fallback" + note="multim_fallback:no_api_key" 标签。
    mbb.add_argument("--reviewer", choices=("heuristic", "multim"), default="heuristic",
                     help="L4 复核器选择：heuristic（默认，无外部依赖）/ "
                          "multim（真 LLM 文本理解；OpenAI gpt-4o-mini / "
                          "Anthropic claude-3-5-haiku 双通道，无 key 降级启发式）")
    mbb.set_defaults(func=cmd_mediabrowse)



    rep = sub.add_parser("report", help="汇总 P1 分支分布")
    rep.add_argument("--out", default=None)
    rep.set_defaults(func=cmd_report)

    # 命名不叫 check：那已经是「查 obscura 能力」了，两个都叫 check
    # 会让人以为 check-archives 也要浏览器。它不联网、不要 OBSCURA_EXE。
    ck_a = sub.add_parser("check-archives", help="P1 存档完整性体检（不联网）")
    ck_a.add_argument("--out", default=None, help="P1 存档目录")
    ck_a.add_argument("--fail-on-degraded", action="store_true",
                      help="把 DEGRADED 也算失败。默认只拦 FATAL——"
                           "降级样本仍可用，只是不能直接当训练数据")
    ck_a.set_defaults(func=cmd_check_archives)

    # P5 的验收工具：同一批任务在两个执行层上各跑一遍，逐条比（§6.1）。
    # 与 check-archives 的分工：那个问「每份存档背后有没有东西」，
    # 这个问「换了一层之后分布变成什么样了」。
    cmp_d = sub.add_parser(
        "compare-drivers",
        help="双跑对账：同一批任务在两个执行层上的分布差（不联网）",
    )
    cmp_d.add_argument("--a", required=True,
                       help="A 侧（**基线**，通常是 obscura）的 P1 存档目录")
    cmp_d.add_argument("--b", required=True,
                       help="B 侧（候选，通常是 camofox）的 P1 存档目录")
    cmp_d.add_argument("--a-label", default="A")
    cmp_d.add_argument("--b-label", default="B")
    cmp_d.add_argument("--json", default=None,
                       help="把完整报告写成 JSON（负样本原文、逐分支读数都在里面）")
    cmp_d.set_defaults(func=cmd_compare_drivers)

    rp = sub.add_parser("replay", help="感知层回放：在存档的真实观察上跑感知实现（不联网）")
    rp.add_argument("--out", default=None, help="P1 存档目录")
    rp.add_argument("--perceptor", choices=("rule", "llm", "both"), default="rule",
                    help="默认只跑规则版（**不需要任何 LLM 后端**，"
                         "于是「W1 在真实数据上答得出来几道」完全离线可测）")
    rp.add_argument("--limit", type=int, default=0, help="只回放前 N 份存档；0 = 全部")
    rp.add_argument("--show", type=int, default=20, help="列出前 N 条分歧")
    rp.set_defaults(func=cmd_replay)

    bd = sub.add_parser("build", help="P1 → P2 → P3 组装（不联网，不开浏览器）")
    bd.add_argument("--out", default=None, help="P1 存档目录")
    bd.add_argument("--stage", choices=("p2", "p3", "all", "failclosed"),
                    default="all",
                    help="只跑 P2（读 P1）/ 只跑 P3（读 P2）/ 两段都跑 / "
                         "只造**缺件负样本线**（fail-closed 第三类信号，"
                         "落 `failclosed_samples/`，**不进主池**）")
    bd.add_argument("--overwrite", action="store_true",
                    help="覆盖已落盘的产物。**默认不覆盖**——重建批次不该"
                         "悄悄抹掉别人标好的样本")
    bd.add_argument("--include-legacy", action="store_true",
                    help="**也重建旧面**（obscura-1 / camoufox-1）的 P2/P3。"
                         "默认不重建——旧面是只读存量（owner 裁定 2026-11-10），"
                         "清过的 legacy 池不该自己长回来")
    bd.add_argument("--rationale-era",
                    choices=(builder.ERA_ALL,
                             "pre_action", "post_hoc"),
                    default=builder.ERA_ALL,
                    help="只落这一代 rationale 口径的样本。**默认 all**——"
                         "P2 也是评估语料，默认不悄悄少数据；但 all 而两代"
                         "并存时会显式报「混批」。同口径批次用 pre_action")
    bd.add_argument("--refined-dir", default=None,
                    help="**精炼旁挂目录**（默认 output/pipeline/refined/）。"
                         "只在 --mode semantic 下用：按存档名读旁挂，用模型选出的"
                         "行重建正文；读不到就**整条回退完整原文**（不裁剪）")
    bd.add_argument("--mode", choices=("window", "semantic", "full"),
                    default=None,
                    help="**渲染模式**（默认 semantic）：semantic = 正文 / 元素 /"
                         "链接三段都由模型选，渲染层逐字重建（要配 --refined-dir；"
                         "旁挂不可用时整条回退完整原文）；window = 按 agent 运行时"
                         "回执的窗口投影（正文 4000 字 / 元素 50 条 / 链接 20 条，"
                         "读原语各按自己的窗口）；full = 完整保留 P1 原文")
    bd.add_argument("--semantic", dest="semantic", action="store_true",
                    default=None,
                    help="旧开关，等价 --mode semantic：模型选行重建，"
                         "**没有字数硬顶**；旁挂不可用时**整条回退完整原文**")
    bd.add_argument("--no-semantic", dest="semantic", action="store_false",
                    help="旧开关，等价 --mode full（完整保留 P1 原文）")
    bd.set_defaults(func=cmd_build)

    tv = sub.add_parser(
        "task-view",
        help="P1 → T 落盘（per-Run 完整任务视图，给 LS 上传 / 复核用；不联网）",
    )
    tv.add_argument("--p1", nargs="+", default=None,
                    help="指定一份或多份 P1 存档路径（可重跑某几条）")
    tv.add_argument("--all", action="store_true",
                    help="渲染 --out 目录下全部 P1 存档")
    tv.add_argument("--out", default=None,
                    help="P1 存档目录（--p1 不传时也作默认根）")
    tv.add_argument("--overwrite", action="store_true",
                    help="覆盖已存在的 T 视图。**默认不覆盖**——重建批次不该"
                         "悄悄抹掉别人刚标好的视图")
    tv.add_argument("--include-legacy", action="store_true",
                    help="**也重建旧面**（obscura-1 / camoufox-1）的任务视图。"
                         "默认不重建——旧面是只读存量（owner 裁定 2026-11-10），"
                         "清过的 legacy 池不该自己长回来")
    tv.add_argument("--backfill-from-filename", dest="backfill_from_filename",
                    action="store_true", default=True,
                    help="**过渡期策略**：存量 P1 JSON 顶层缺 ``run_id`` 时，"
                         "从文件名 ``<task>__<run>.json`` 派生补到内存 dict，"
                         "渲染出 T 视图（**不写回盘**）。新 P1（archive.write "
                         "增量六十一修复后自带）该参数无操作。要走纯纪律路径"
                         "（缺字段就 skipped）传 ``--no-backfill-from-filename``")
    tv.add_argument("--no-backfill-from-filename",
                    dest="backfill_from_filename", action="store_false",
                    help="显式关闭过渡期回填（缺字段就 skipped，不静默派生）")
    tv.add_argument("--refined-dir", default=None,
                    help="**精炼旁挂目录**（默认 output/pipeline/refined/）。"
                         "只在 --mode semantic 下用；读不到就**整条回退完整原文**"
                         "（不裁剪）")
    tv.add_argument("--mode", choices=("window", "semantic", "full"),
                    default=None,
                    help="**渲染模式**（默认 semantic，与 build 同一个解析器）："
                         "semantic = 模型选行逐字重建（要配 --refined-dir；旁挂"
                         "不可用时整条回退完整原文）；window = 按 agent 运行时回执"
                         "的窗口投影；full = 完整保留 P1 原文")
    tv.add_argument("--semantic", dest="semantic", action="store_true",
                    default=None,
                    help="旧开关，等价 --mode semantic：模型选行，**没有字数硬顶**；"
                         "旁挂不可用时整条回退原文")
    tv.add_argument("--no-semantic", dest="semantic", action="store_false",
                    help="旧开关，等价 --mode full（完整保留 P1 原文）")
    tv.set_defaults(func=cmd_task_view)

    rf = sub.add_parser(
        "refine",
        help="P1 → 精炼旁挂：让模型挑正文该留的行（**要 LLM 后端**，不开浏览器）",
    )
    rf.add_argument("--out", default=None, help="P1 存档目录")
    rf.add_argument("--p1", nargs="+", default=None,
                    help="指定一份或多份 P1 存档路径（可重跑某几条）")
    rf.add_argument("--limit", type=int, default=0,
                    help="只处理前 N 份存档；0 = 全部")
    rf.add_argument("--refined-dir", default=None,
                    help="旁挂落盘目录（默认 output/pipeline/refined/）")
    rf.add_argument("--max-calls", type=int, default=200,
                    help="**整批**最多发多少次 LLM 请求；0 = 不限。"
                         "超了就停，剩下的档案不精炼（训练观察保留全文，"
                         "并显式报出来）")
    rf.add_argument("--progress-log", default=None,
                    help="进度日志路径（JSONL，一行一事件；默认 "
                         "<refined-dir>/_progress.jsonl）。每次运行覆盖。"
                         "旁挂整份算完才写、stdout 又是块缓冲，长批要靠它"
                         "回答「卡在第几次调用」")
    rf.add_argument("--no-progress-log", action="store_true",
                    help="不写进度日志（默认写）")
    rf.add_argument("--dry-run", action="store_true",
                    help="只算计划（几份存档、几次请求），不发请求、不写盘")
    rf.add_argument("--semantic", action="store_true",
                    help="**语义模式**（H-41 阶段 2）：正文 / 元素 / 链接"
                         "**三段都由模型选**（一个连续编号空间），"
                         "**没有行数上限、没有字数硬顶**。写出的旁挂带 "
                         "protocol=select.v2，渲染层据此启用语义渲染；"
                         "不带 --semantic 写出的旁挂**只选正文**"
                         "（protocol=select.v1），语义渲染**不认**")
    rf.set_defaults(func=cmd_refine)

    pg = sub.add_parser(
        "purge-run",
        help="回滚一个 run：删它的存档 + 它并进 negative.jsonl 的行")
    pg.add_argument("--run-id", required=True,
                    help="存档文件名里 __ 后半段（T001__b3a3548a.json → b3a3548a）")
    pg.add_argument("--out", default=None, help="P1 存档目录")
    pg.add_argument("--apply", action="store_true",
                    help="**默认只列不删**。池是训练数据的直接输入，删错不可逆")
    pg.set_defaults(func=cmd_purge_run)

    rg = sub.add_parser(
        "regenerate-rationales",
        help="存量 rationale 重生成（INC46：事后反思 → 动作前动机）")
    rg.add_argument("--out", default=None, help="P1 存档目录")
    rg.add_argument("--only", default=None,
                    help="只重生成这一份存档（文件名，如 E005__e35b7455.json）")
    rg.add_argument("--dry-run", action="store_true",
                    help="**默认建议先跑它**：只打印将重写多少条，不写盘、"
                         "不备份、不调 LLM")
    rg.add_argument("--only-old", action="store_true",
                    help="整批跑时**该加**：只动旧口径单元（无 unit 级 "
                         "reflection 键）与已跨代但仍有未写步骤的单元；"
                         "已完整的单元一个字节都不动、不花 LLM 调用")
    rg.set_defaults(func=cmd_regenerate_rationales)
    return p


def main(argv: list[str] | None = None) -> int:
    _reconfigure_stdio()
    args = build_parser().parse_args(argv)
    # ⚠️ **已作废的开关当场报错**（2026-10-26）：``--headful`` 在 camofox
    # 面上没有对应物（浏览器由上游 REST 服务持有）。**静默忽略**是最坏的一种
    # 处理——老脚本以为切了有头口径，实际跑的是另一套，而报告上看不出异常。
    if getattr(args, "headful", False):
        print(f"[FAIL] {_HEADFUL_RETIRED_HINT}", file=sys.stderr)
        return 2
    # 运行日志（2026-10-16）：只在**真实 CLI 入口**配置，不在
    # ``cmd_run`` 里——测试直接调 ``cmd_run`` / ``_run_plan``（手工
    # Namespace），在那里读 ``args.log_level`` 会打出新的必填字段；
    # 放这里则 ``getattr`` 拿不到就跳过，别的子命令零感知。
    # ``basicConfig`` 对已配置的 root 是 no-op，pytest 的日志插件
    # 先接管时不会打架。
    level_name = getattr(args, "log_level", None)
    if level_name:
        logging.basicConfig(
            level=getattr(logging, level_name.upper(), logging.INFO),
            format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
        )
    if args.cmd == "review" and getattr(args, "apply", False):
        return cmd_apply_review(args)
    # 要不要走 asyncio **从函数本身推，不从命令名查表**。
    #
    # 原来是一份手写的命令名清单，于是每加一个子命令都得记得改它——
    # 漏改的后果是 `asyncio.run(0)`：`ValueError: a coroutine was
    # expected`，**而且崩在所有输出之后**。清单看起来干完了活，
    # 退出码却是非零，``--apply`` 那类命令尤其吓人：输出打完了，
    # 像是执行过，其实整条命令被判失败。
    #
    # 两份东西必须一致时，**别让第二份存在**——它和第一份不同源，
    # 而不同源的后果是安静地不一致（见避坑指南 §一）。
    if inspect.iscoroutinefunction(args.func):
        return asyncio.run(args.func(args))
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

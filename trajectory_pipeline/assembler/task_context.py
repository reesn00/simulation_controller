"""首轮 user 消息里的**任务给的候选网址**——P3 与 T 共用一份模板。

为什么需要它
------------

运行时每个访问点的 agent 拿到一份任务视图（``agent_loop._task_view``），
里面有 ``candidate_url`` 与 ``site_title``——**那一步 ``goto`` 的网址是任务
给的，不是它从观察里看到的**。P3 / T 的首轮 user 只有用户原话，于是窗口档
（``observation_view`` 的 ``window``）下「打开候选网址」这个动作在上下文里
**找不到出处**：搜索页回执只带前 20 条链接，候选网址通常排在后面。

旧 ``semantic`` 档没暴露这个问题，是因为 ``keep``（下一步动作的目标）把
候选网址**无条件补回**了上一条观察的链接里——那是用未来动作预筛观察，
不是模型当时真的看到了它。

本模块把这份任务上下文补回首轮 user。**两段投影共用同一个函数**，
字面一致不靠人盯（与 :mod:`assembler.closing` 同款纪律：P3 与 T 刻意不互相
import，共用模板住在第三方模块里）。

口径
----

- **只列任务真的给出去的网址**：P2 取 ``site_outcomes[].url``（每个访问点
  的候选链接，已剔掉被排除平台的 unit），T 从 P1 的 ``visits[i].url`` 取，
  两侧用同一份剔除判据；
- **按访问顺序**列，**按网址去重**（两个访问点跳到同一个地址只列一次）；
- ``user_prompt`` 为空 ⇒ 返回空串 ⇒ **不发 user 消息**（P3 第 4 条判断不变：
  用户一句话都不说不是合法事实）；
- 没有候选网址 ⇒ 首轮 user 就是用户原话（老样本逐字不变）。
"""

from __future__ import annotations

from typing import Iterable

#: 候选网址块的表头。**两段投影逐字共用**——改这里就够。
CANDIDATE_HEADER = "任务提供的候选网址："


def candidate_block(rows: Iterable[tuple[str, str]]) -> str:
    """``[(网址, 标题), …]`` → 候选网址块；没有可列的 ⇒ 空串。

    标题为空时只列网址（老存档的 ``candidates[]`` 可能没配到标题）。
    标题里的换行折成空格——一行一个候选，别把块撑成多段。
    """
    seen: set[str] = set()
    lines: list[str] = []
    for url, title in rows:
        url = str(url or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        label = " ".join(str(title or "").split())
        lines.append(f"{len(lines) + 1}. {url}" + (f"（{label}）" if label else ""))
    if not lines:
        return ""
    return CANDIDATE_HEADER + "\n" + "\n".join(lines)


def first_user_content(user_prompt: str, rows: Iterable[tuple[str, str]]) -> str:
    """首轮 user 消息的正文：**用户原话 + 候选网址块**。

    返回空串 = 不发这条消息（``user_prompt`` 为空）。有用户原话但没有候选
    网址时，返回的就是用户原话本身。
    """
    user = str(user_prompt or "")
    if not user:
        return ""
    block = candidate_block(rows)
    return f"{user}\n\n{block}" if block else user


__all__ = ["CANDIDATE_HEADER", "candidate_block", "first_user_content"]

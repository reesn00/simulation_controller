"""轨迹评估的命令行入口。

用法（参数以 ``--help`` 为准）::

    python -m trajectory_pipeline.evaluation.trajectory_eval \
        --views <batch>/views [--archives <batch>] [--gold g.json] [--no-llm]

四种输入（互斥）：``--views`` / ``--batch`` / ``--record`` / ``--records``。

退出码契约
----------
====  ==============================================================
0     报告已落盘，``decision ∈ {go, insufficient}``
      （``--fail-on-insufficient`` 时 insufficient 也退 1）
1     报告已落盘，``decision == pause``（有 invalid / failed / veto）
2     没跑起来：参数冲突、目录/文件缺失或为空、视图映射全缺、
      视图投影不一致、LLM 配置缺失且未 ``--no-llm``、金标不可用
====  ==============================================================

**先落盘再退码**：``pause`` 也要留下报告；配置问题不产半份结果。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from trajectory_pipeline.evaluation.judge_backend import judge_client_from_env
from trajectory_pipeline.evaluation.trajectory_eval import inputs
from trajectory_pipeline.evaluation.trajectory_eval import report as rpt
from trajectory_pipeline.evaluation.trajectory_eval.bridge import (
    evaluate_trajectories,
)
from trajectory_pipeline.llm.client import LLMUnavailable

#: 新树产物根（AGENTS 规则 4）。parents: [0] trajectory_eval, [1] evaluation,
#: [2] trajectory_pipeline。
_DEFAULT_OUT_ROOT = (
    Path(__file__).resolve().parents[2] / "output" / "pipeline" / "trajectory_eval"
)


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python -m trajectory_pipeline.evaluation.trajectory_eval",
        description=(
            "对外部 OpenAI 轨迹跑 D-2/D-3/D-9、站点四项、B-1..B-5，"
            "产出六态报表与放行结论（rubric 与评分器同 evaluation/scorers）。"
        ),
        epilog=(
            "P3 视图映射：trajectory_id ← <sid>_openai.json 文件名；"
            "task_id/title/tool_surface ← <sid>_meta.json；"
            "driver/created_at/run_config/candidates ← --archives 下同 sid 的"
            " P1 存档（缺省仅保留 tool_surface，相关断言记「测不成」）。"
            "默认先做投影一致性检查，漂移视图退 2；可用 --no-verify-views 跳过。"
        ),
    )
    source = ap.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--views", type=Path, metavar="DIR", help="P3 交付视图目录（*_openai.json）")
    source.add_argument(
        "--batch", type=Path, metavar="DIR",
        help="批目录：等价于 --views <DIR>/views --archives <DIR>")
    source.add_argument(
        "--record", type=Path, metavar="FILE", help="单份 TrajectoryRecord JSON")
    source.add_argument(
        "--records", type=Path, metavar="FILE", help="JSONL，一行一条轨迹")

    ap.add_argument(
        "--archives", type=Path, metavar="DIR",
        help="P1 存档目录（只配 --views）：补 driver/created_at/run_config/candidates")
    ap.add_argument("--gold", type=Path, metavar="FILE", help="金标 JSON（§1.4）")
    ap.add_argument(
        "--no-llm", action="store_true",
        help="不建 LLM 客户端：D-2/D-3/D-9 与判读链全部 fail-closed（离线跑）")
    ap.add_argument(
        "--split", default="calibration",
        help="金标读哪一档，写进 B-5 口径（默认 calibration）")
    ap.add_argument("--limit", type=int, metavar="N", help="只评前 N 条")
    ap.add_argument(
        "--per-sample", action="store_true", help="逐条打印 trajectory_id 与状态")
    ap.add_argument(
        "--out", type=Path, metavar="FILE",
        help="报表路径（默认 output/pipeline/trajectory_eval/<UTC 时间戳>/report.json）")
    ap.add_argument(
        "--fail-on-insufficient", action="store_true",
        help="把 insufficient 也当失败（退 1），供 CI 卡口使用")
    ap.add_argument(
        "--no-verify-views", action="store_true",
        help="跳过投影一致性检查（只影响 --views/--batch）")
    return ap


def _resolve_inputs(args: argparse.Namespace) -> inputs.LoadedInputs:
    if args.archives is not None and args.views is None and args.batch is None:
        raise inputs.InputError("--archives 只能配合 --views/--batch 使用")
    if args.limit is not None and args.limit <= 0:
        raise inputs.InputError("--limit 必须是正整数")
    if args.batch is not None:
        return inputs.load_views(
            args.batch / "views",
            args.batch,
            verify=not args.no_verify_views,
            limit=args.limit,
        )
    if args.views is not None:
        return inputs.load_views(
            args.views,
            args.archives,
            verify=not args.no_verify_views,
            limit=args.limit,
        )
    if args.record is not None:
        return inputs.load_record(args.record)
    return inputs.load_records(args.records, limit=args.limit)


def _llm_client(args: argparse.Namespace) -> Any:
    if args.no_llm:
        return None
    try:
        client = judge_client_from_env()
    except LLMUnavailable as exc:
        raise inputs.InputError(f"LLM 配置不完整：{exc}") from exc
    if client is None:
        raise inputs.InputError(
            "TRAJECTORY_LLM_* 一个都没配。离线跑请显式加 --no-llm；"
            "要评 D-2/D-3/D-9 请先配置后端"
        )
    return client


def _default_out() -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = _DEFAULT_OUT_ROOT / stamp
    suffix = 2
    while base.exists():
        base = _DEFAULT_OUT_ROOT / f"{stamp}-{suffix}"
        suffix += 1
    return base / "report.json"


def _write_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _summary(payload: Mapping[str, Any], out: Path, *, llm: str) -> str:
    counts: dict[str, int] = {}
    for row in payload.get("trajectories") or ():
        status = str(row.get("status") or "")
        counts[status] = counts.get(status, 0) + 1
    decision = str((payload.get("release_decision") or {}).get("decision") or "")
    parts = [
        f"decision={decision}",
        f"rows={len(payload.get('trajectories') or ())}",
        f"scored={counts.get('scored', 0)}",
        f"partial={counts.get('partial', 0)}",
        f"invalid={counts.get('invalid', 0)}",
        f"failed={counts.get('failed', 0)}",
        f"llm={llm}",
        f"out={out}",
    ]
    return " ".join(parts)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        loaded = _resolve_inputs(args)
        ids = [str(r.get("trajectory_id") or "") for r in loaded.records]
        duplicates = sorted({i for i in ids if i and ids.count(i) > 1})
        if duplicates:
            raise inputs.InputError(
                f"trajectory_id 重复：{duplicates}——同一 id 的两条运行不能"
                "并存于一份报表（拆批或改用唯一 id）")
        gold = inputs.load_gold(args.gold)
        client = _llm_client(args)
        report = evaluate_trajectories(
            loaded.records,
            gold=gold,
            llm_client=client,
            split=args.split,
        )
    except inputs.InputError as exc:
        print(f"[trajectory-eval] {exc}", file=sys.stderr)
        return 2

    payload = report.to_json()
    out = args.out or _default_out()
    provenance = {
        **loaded.provenance,
        "llm": "present" if client is not None else "absent",
        "gold": str(args.gold.resolve()) if args.gold else None,
        "split": args.split,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        _write_atomic(out, payload)
        _write_atomic(out.with_suffix(".inputs.json"), provenance)
    except OSError as exc:
        print(f"[trajectory-eval] 报表落盘失败：{exc}", file=sys.stderr)
        return 2

    if args.per_sample:
        for row in payload.get("trajectories") or ():
            print(f"{row.get('trajectory_id')} {row.get('status')}")
    print(_summary(payload, out, llm=provenance["llm"]))

    decision = str((payload.get("release_decision") or {}).get("decision") or "")
    if decision == rpt.DECISION_PAUSE:
        return 1
    if args.fail_on_insufficient and decision == rpt.DECISION_INSUFFICIENT:
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

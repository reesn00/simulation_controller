#### 项目归档
##### 架构调整新项目地址
https://github.com/reesn00/trajectory_data_engineering

# trajectory_pipeline · Agent 轨迹合成管线

采集**可归因**的 Agent 浏览器操作轨迹，产出训练工具调用智能体的样本。当前场景是在线视频：用户想看某部作品，agent 要找到能正常播放的网址。

**代码层做护栏、LLM 层做探索、persona 管输入分布。** agent runtime 选动作、选看哪一块、自报终局；代码掌握预算、终止判定、处置映射、分支记账与落盘——分支名只能由代码从封闭集里产生。

任务生成 → 代码执行（agent 探索 + 拦截闸门 + 终局验收）→ rationale 生成与闸门 → 样本组装 → 评估

- **一条 = 一条轨迹 = 一个 Run**：P1 存档（证据）→ P2 样本 → P3 训练视图 / T 任务视图。
- 训练观察默认按 agent 运行时回执的窗口投影——**模型当时看到什么，训练就喂什么**。
- 训练送模型用 P3 的 `openai` 视图（function-calling）；`messages` 是降级形态。

## 快速开始

```powershell
uv sync --group dev

# 采样任务（不联网）
uv run python -m trajectory_pipeline.executor.cli gen -n 20 --seed 7 --out $P/plan.json
# 跑（联网）
uv run python -m trajectory_pipeline.executor.cli run --plan $P/plan.json --limit 5
# 单条跑：--title 必给，不拿 --task-id 顶替
uv run python -m trajectory_pipeline.executor.cli run --task-id T001 --title 功夫

# 组装（不联网）
uv run python -m trajectory_pipeline.executor.cli build --overwrite
uv run python -m trajectory_pipeline.executor.cli task-view --all --overwrite

# 门禁与报表（不联网）
uv run python -m trajectory_pipeline.executor.cli report --out $P
uv run python -m trajectory_pipeline.executor.cli check-archives

# 评估（独立入口）
uv run python -m trajectory_pipeline.evaluation.cli

uv run python -m pytest -q
```

`$P` = `trajectory_pipeline/output/pipeline`。其余子命令（复核、池维护、取证探针、精炼等）与全部参数以 `python -m trajectory_pipeline.executor.cli --help` 为准。

## 目录

```text
trajectory_pipeline/
├─ taskgen/       模块 1  任务生成：骨架 × persona 采样
├─ executor/      模块 2  代码执行循环 —— 控制流在这里，不在任何 LLM 里
├─ perception/    模块 3  判断题注册表 + 规则 / LLM 两版实现（可替换插件）
├─ rationale/     模块 4  rationale 边写边生成 + 一致性闸门三查
├─ assembler/     模块 5  组装与切分（P2 样本 / P3 三视图 / T 任务视图）
├─ refine/        正文精炼：模型只选行，产物落旁挂，不回写 P1
├─ evaluation/    模块 6  评估（评分器 + rubric + 黄金集 + 校准门禁 + LS 桥接）
├─ common/        跨模块地基（元素方言原语、原子写、字段上限）
├─ llm/           LLM 客户端 + 结构化输出解析（全树唯一出口）
├─ storage/       P3 / T 视图读写收拢点
├─ toolcatalog/   训练侧工具声明的唯一真源
├─ docs/          架构总览
├─ research/      研究脚本与证据
└─ output/pipeline/   全部产物（gitignored）
```

顶层另有几个跨层地基（`outcomerules/` · `projection.py` · `sample_gate.py` · `judgement_causes.py`）：互不 import 的两边都要用的口径挂在顶层。依赖方向单向、禁止回指，由 AST 契约测试盯着。

## 现行文档

| 文档 | 回答什么 |
|---|---|
| [`AGENTS.md`](AGENTS.md) | 开发规则、流程纪律、安全红线 —— **动手前先读** |
| [`trajectory_pipeline/docs/01-架构总览.md`](trajectory_pipeline/docs/01-架构总览.md) | 模块地图、控制流、判断点、失败分支全集 |
| [`trajectory_pipeline/evaluation/scorers/在线视频场景rubric.md`](trajectory_pipeline/evaluation/scorers/在线视频场景rubric.md) | 判分标准本体 |

事实以代码为准：数据契约看 `assembler/schema.py` 与 `tests/contract/`，工具声明看 `toolcatalog/`。

## 备注

- **执行层**是 camofox-browser（经 MCP stdio 适配器，浏览器由上游 REST 服务持有）。camoufox 一支已退役、接不回来；obscura 仅 `--driver obscura` 显式点名才跑。必需配置缺失即报错，不静默降级。
- **`archive/`** 是 v1 全量代码与历史文档的只读封存：可读、不可改、不可 import。

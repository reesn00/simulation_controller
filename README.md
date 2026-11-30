# trajectory_pipeline · Agent 轨迹合成管线

采集**可归因**的 Agent 浏览器操作轨迹：任务生成 → 代码执行 → 语义感知 → 样本组装 → 评估。

核心主张：**代码层做护栏、LLM 层做探索、persona 管输入分布**。

## 三份现行文档

| 文档 | 回答什么 |
|---|---|
| [`AGENTS.md`](AGENTS.md) | 开发规则、流程纪律、安全红线 —— **动手前先读** |
| [`trajectory_pipeline/docs/01-架构总览.md`](trajectory_pipeline/docs/01-架构总览.md) | 模块地图、控制流、四个判断点、失败分支全集 |
| [`trajectory_pipeline/evaluation/scorers/在线视频场景rubric.md`](trajectory_pipeline/evaluation/scorers/在线视频场景rubric.md) | 判分标准本体 |

**事实以代码为准**：数据契约看 `trajectory_pipeline/assembler/schema.py` 与
`trajectory_pipeline/tests/contract/`；工具声明看 `trajectory_pipeline/toolcatalog/`；
命令参数看 `python -m trajectory_pipeline.executor.cli --help`。

历史文档在 [`archive/docs/`](archive/docs/)——**只读归档，AI 智能体禁止引用其内容**。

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

`$P` = `trajectory_pipeline/output/pipeline`。

**现行执行层是 camofox-browser**（走 MCP stdio 适配器）。camoufox 那一支已退役，
**接不回来**；obscura 仅保留为回溯路径（`--driver obscura` 显式点名才跑）。
必需配置缺失即报错，不静默猜测或降级。

## 目录

```text
trajectory_pipeline/
├─ taskgen/       模块 1  任务生成 + persona 画像库
├─ executor/      模块 2  代码执行循环 —— 控制流在这里，不在任何 LLM 里
├─ perception/    模块 3  语义感知 —— 可替换插件（rule / llm）
├─ rationale/     模块 4  rationale 边写边生成 + 一致性闸门三查
├─ assembler/     模块 5  组装与切分（P2 样本 / P3 三视图 / T 任务视图）
├─ evaluation/    模块 6  评估体系（评分器 + 黄金集 + scout 门禁 + LS 双向）
├─ common/        跨模块地基（元素方言原语 + 原子写）
├─ llm/           LLM 客户端 + 结构化输出解析（全树唯一出口）
├─ storage/       P3 / T 视图读写收拢点
├─ toolcatalog/   训练侧工具声明的**唯一真源**
├─ docs/          现行文档（架构总览 + rubric）
├─ research/      研究脚本与证据
└─ output/pipeline/   全部产物（gitignored）
```

依赖方向单向、禁止回指，四条不可破的边由 AST 契约测试盯着——详见架构总览。

## 存量 v1

`archive/v1/` 是 v1 全量代码的封存快照，**只读参考**——可读代码抄思路，
禁止 import、禁止修改。需要某项能力时在 `trajectory_pipeline/` 重写。

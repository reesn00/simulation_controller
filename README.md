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

# 列出阶段、校验配置、预演完整流程。以下命令不采集、不调用模型。
uv run python -m trajectory_pipeline.orchestration.cli list-stages
uv run python -m trajectory_pipeline.orchestration.cli validate -c collect_eval_scout
uv run python -m trajectory_pipeline.orchestration.cli run -c collect_eval_scout --dry-run
uv run python -m pytest -q
```

正式运行需准备 camofox 和相应模型配置。将[完整流程示例](trajectory_pipeline/orchestration/configs/collect_eval_scout.yaml)复制为本地 YAML，为新批次设置唯一的 `run.batch_id`。将下面的 `$config` 指向该文件。示例默认采样一条任务。

```powershell
$config = "trajectory_pipeline/output/pipeline/my_batch.yaml"
uv run python -m trajectory_pipeline.orchestration.cli validate -c $config
# 正式执行会启动浏览器并消耗模型额度
if ($LASTEXITCODE -eq 0) {
    uv run python -m trajectory_pipeline.orchestration.cli run -c $config
}
```

产物位于 `trajectory_pipeline/output/pipeline/<batch_id>/`。若 `evidence_review` 阶段显示 `paused`，本轮返回 `insufficient` 和退出码 2。逐档打开证据，在批次的 `orchestration/review.json` 填写 `reviewer`、带时区的 `reviewed_at`、`verdict`（`approved` 或 `rejected`）和指向本档非空证据的 `evidence_ref`（JSON Pointer）。保持批次、指纹、文件名和运行编号不变，再用原配置执行 `uv run python -m trajectory_pipeline.orchestration.cli resume -c $config`。

完整参数见 `python -m trajectory_pipeline.orchestration.cli --help` 和[阶段注册表](trajectory_pipeline/orchestration/registry.py)。治理、回滚与重试的适用范围见[编排方案](trajectory_pipeline/docs/02-插件化编排层方案.md)。

## 目录

```text
trajectory_pipeline/
├─ orchestration/ 统一入口、阶段注册、校验、授权与恢复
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
├─ docs/          架构总览与编排方案
├─ research/      研究脚本与证据
└─ output/pipeline/   全部产物（gitignored）
```

顶层另有几个跨层地基（`outcomerules/` · `projection.py` · `sample_gate.py` · `judgement_causes.py`）：互不 import 的两边都要用的口径挂在顶层。依赖方向单向、禁止回指，由 AST 契约测试盯着。

## 现行文档

| 文档 | 回答什么 |
|---|---|
| [`AGENTS.md`](AGENTS.md) | 开发规则、流程纪律、安全红线 —— **动手前先读** |
| [`trajectory_pipeline/docs/01-架构总览.md`](trajectory_pipeline/docs/01-架构总览.md) | 模块地图、控制流、判断点、失败分支全集 |
| [02-插件化编排层方案](trajectory_pipeline/docs/02-插件化编排层方案.md) | 流程配置、阶段契约、人工核验、授权与恢复 |
| [`trajectory_pipeline/evaluation/scorers/在线视频场景rubric.md`](trajectory_pipeline/evaluation/scorers/在线视频场景rubric.md) | 判分标准本体 |

事实以代码为准：数据契约看 `assembler/schema.py` 与 `tests/contract/`，工具声明看 `toolcatalog/`。

## 备注

- **执行层**是 camofox-browser（经 MCP stdio 适配器，浏览器由上游 REST 服务持有）。旧驱动证据按存档中的驱动标识读取。必需配置缺失即报错，不静默降级。
- **`archive/`** 是 v1 全量代码与历史文档的只读封存：可读、不可改、不可 import。

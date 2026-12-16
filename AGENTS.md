# AGENTS.md

## 项目

采集**可归因**的 Agent 浏览器操作轨迹：任务生成 → 代码执行 → 语义感知 → 样本组装 → 评估。

核心原则：**代码层做护栏，LLM 层做探索，persona 管输入分布。**

仓库有两代架构：

- **v2**：`trajectory_pipeline/`，当前唯一开发目标。本地 agent runtime 负责探索，本地代码负责护栏，camofox 提供浏览器能力。
- **v1**：`archive/v1/`，已冻结。只读参考，禁止 import、禁止修改；需要某项能力时在新树重写。

## 开发纪律

1. 所有新代码、CLI、测试和文档写入 `trajectory_pipeline/`。
2. 跨树或外部能力通过进程边界复用，例如 MCP / HTTP，不使用 Python 跨树 import。
3. 仓库根 `pyproject.toml` 与 `.gitignore` 仅可作为构建、门禁和产物忽略接线修改。
4. 新树产物统一写入 `trajectory_pipeline/output/pipeline/`。
5. 工具声明只有 `trajectory_pipeline/toolcatalog/` 一个真源。P2、P3、T 视图中的工具声明必须由它投影，不得手抄；修改后按 CLI 重建受影响产物。
6. 工具面由 P1 的 `RunRecord.driver` 经 `surface_of_driver()` 折算，不手填、不猜测；未知 driver 必须报错。
   - `click`：obscura 面使用 `{tag,label}`，aria 面使用 `{role,name}`。
   - camofox 是当前执行层；obscura 仅保留为回溯路径。
   - camoufox 工具面已停止产出，但必须继续支持读取旧证据。
7. 不使用“LLM 是传感器，不是驾驶员”的旧定义；现行边界以下文为准。

## 安全与数据红线

- 凭据不得提交、打包、复制到测试、文档或日志。
- 不保存 raw CoT、Cookie、Authorization Header 或浏览器 Profile。经 `thought_refactor` 精修的 `refined CoT` 是允许的训练制品。
- 能力不可用时结论必须 fail-closed：返回 `answer=None`，绝不猜测。
- `None` 只表示结论不可得，不中断采集；只有 `False` 才中断采集。
- 禁止投票或集成；分歧必须暴露给人判断。

## 控制流边界

| 执行器（代码） | agent runtime（LLM） |
|---|---|
| 掌握浏览器会话、红线闸门、预算、终止判定、处置映射、分支记账、终局验收和落盘 | 负责动作选择、观察内容选择和终局自报 |
| 不得把分支决定权、成功判定权、会话管理权或批次调度权交给 LLM | 不得直接产生分支标签 |

代码必须保留步数、LLM 调用、超时预算，以及终止、处置和分支记账能力。分支名只能由代码从封闭集合中产生。

感知层作为静态资产提供判断题文本、分支记账映射和规则检测器；热路径上只保留终局验收，例如检查播放器是否真正启动。

执行器推送的回执属于观察，不进入训练 `tool_calls`；agent 主动发起的读取属于动作，进入 `tool_calls`。

## 样本与分支纪律

- 每条分支都必须有对应样本；负样本不是副产品。
- `unresolved`、`trailer_suspect`、`player_unverified` 不是负样本，不得混入负样本池。
- 并池发生在写入时，不在读取时推导；新分支不回溯改写历史存档，必须保留批次元数据。
- 贴标签前核对 `branches.BRANCH_PRECONDITION`；前置事实不成立时降级为 `unresolved`。

## 命令与验证

- 产品入口统一为 `trajectory_pipeline.orchestration.cli`。使用前运行 `python -m trajectory_pipeline.orchestration.cli --help` 或对应子命令的 `--help`。流程结构看 `orchestration/config.py`，阶段参数看 `orchestration/registry.py` 引用的模型，依赖和门禁看 `orchestration/planner.py`。
- 运行前校验 YAML。新批次使用独立的 `run.batch_id`，恢复时保留原批次身份和配置。采集使用计划和阶段产物引用，禁止用任务编号代替片名。
- 所选阶段的必要配置缺失即报错，不静默猜测或降级。治理操作按预演结果授权。
- 每次真实运行后逐条打开存档核对 evidence。`guardrail_flow.archives_gate` 只做机械检查。流程暂停核验时，由人逐档裁定后才能续跑。
- 不在本文件维护命令副本、环境变量全表或故障清单，避免与实现漂移。

## 文档入口

本仓库**只有四份现行文档**，其余一律归档：

| 文档 | 用途 |
|---|---|
| **本文件** `AGENTS.md` | 开发规则、流程纪律、安全红线 |
| [01-架构总览](trajectory_pipeline/docs/01-架构总览.md) | 模块地图、依赖方向、控制流、判断点、分支、persona 与 v1 目录职责 |
| [02-插件化编排层方案](trajectory_pipeline/docs/02-插件化编排层方案.md) | 流程配置、阶段契约、人工核验、授权与恢复 |
| [在线视频场景 rubric](trajectory_pipeline/evaluation/scorers/在线视频场景rubric.md) | 唯一判分标准本体（与评分代码同处 `evaluation/scorers/`） |

**事实以代码为准，不以文档为准**：数据契约看 `trajectory_pipeline/assembler/schema.py` 与
`trajectory_pipeline/tests/contract/`；工具声明看 `trajectory_pipeline/toolcatalog/`；
命令参数看 `python -m trajectory_pipeline.orchestration.cli --help`。

历史文档在 [`archive/docs/`](archive/docs/)——**只读归档，AI 智能体禁止引用其内容**。
需要 git 历史里的更早版本：`git show <commit>:<path>`。


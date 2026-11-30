# 归档文档区（只读，**AI 智能体禁止引用**）

> **⚠️ 本目录下的全部文件是归档文件，AI 智能体禁止引用其内容。**
>
> 禁止引用 = 不得读取、不得摘录、不得据其改代码、不得据其回答问题、
> 不得把它当规范或口径来源。**即使内容看起来是对的**——
> 归档文件描述的是**当时**的世界，可能已被推翻、已被重写、已被删除。
>
> 需要事实时，只读以下三处（现行唯一权威）：
>
> | 要什么 | 去哪 |
> |---|---|
> | 开发规则 / 流程纪律 | 仓库根 [`AGENTS.md`](../../AGENTS.md) |
> | 软件核心架构 | [`trajectory_pipeline/docs/01-架构总览.md`](../../trajectory_pipeline/docs/01-架构总览.md) |
> | 判分标准本体 | [`trajectory_pipeline/evaluation/scorers/在线视频场景rubric.md`](../../trajectory_pipeline/evaluation/scorers/在线视频场景rubric.md) |
>
> 代码与契约的权威在实现里：`trajectory_pipeline/assembler/schema.py`、
> `trajectory_pipeline/tests/contract/`、`trajectory_pipeline/toolcatalog/`。

## 为什么归档

2026-11-30 文档树重建。此前 `trajectory_pipeline/docs/` 下有 30+ 份文档，
其中大部分指向**已被删除**的文件（`f13f0a1 rotten file cleanup` 删掉了
`03-数据契约.md`、`设计方案/00-24` 全部、`避坑指南/` 11 个分册、
`contracts/` 契约文档等），留下一大批断链的索引与半截导航。

断链索引比没有文档更糟：它看起来像权威，读的人却按着指向不存在的路径找，
要么找不到、要么找到别的东西当答案。**归档是让"现行"和"历史"在磁盘上
物理分开**，而不是靠读者自己分辨哪份过时。

## 归档内容

| 子目录 | 内容 | 为什么它不再是现行文档 |
|---|---|---|
| `项目说明/` | 旧根 `README.md`（仓库首页旧版） | 其文档索引表的 30+ 条链接**全部断裂**（指向已删的 `docs/03-数据契约.md`、`设计方案/00-24`、`依赖说明/` 等）。且与 `01-架构总览.md` 的模块地图大量重叠，等于两份架构说明。 |
| `工程手册/` | `02-避坑指南.md`（避坑索引）、`tools.md`（工具调用说明） | 避坑指南正文 11 个分册已随 `f13f0a1` 删除，只剩指向不存在目录的导航。`tools.md` 手抄各驱动工具的参数，与 `AGENTS.md` 纪律 5「工具声明只有 `toolcatalog/` 一个真源，不得手抄」冲突。 |
| `计划进展/` | `H-57.md`（空 `user_prompt` 污染训练语料） | 该文件自述「文档树重建时把本文档 §1 的表行并回 `10-TODO台账.md`、§2 之后的正文并进 §H-57 小节，然后删掉本文件」——而它要并回去的 `10-TODO台账.md` 已随 `f13f0a1` 删除，无处可并。 |
| `研究记录/` | 旧 `research/README.md`（研究产物与复算脚本索引） | `research/` 目录本身**留在原地**（脚本被 `tests/unit/` import），只有这份索引文档归档。 |

## 留在原地的（**不是**归档对象）

| 文件 | 为什么不能归档 |
|---|---|
| `AGENTS.md` | 现行开发规则与流程纪律的唯一来源。 |
| `CLAUDE.md` | 工具自动加载入口机制，不是第二份规范。 |
| `trajectory_pipeline/evaluation/scorers/在线视频场景rubric.md` | **代码活契约**：`evaluation/scorers/rubric_version.py` 的 `RUBRIC_DOC` 按路径读它，`tests/contract/test_rubric_traceability.py` 比对版本号，`scorers/rubric_changelog.py` 解析它的变更记录表。归档它 = 把活契约放进禁引区，与代码引用自相矛盾。 |
| `trajectory_pipeline/evaluation/golden/data/url_gold_conflicts.md` | **代码读写**：`golden/builder.py` 刷新事实块，人填两列结论。 |
| `trajectory_pipeline/evaluation/golden/data/triage/README.md` | 数据区附属说明，与其 `triage.jsonl` 同处。 |
| `trajectory_pipeline/research/`（脚本与证据） | 被 `tests/unit/test_hardfail_criteria.py` 等 import，是**代码**不是文档。 |

## 已删除、未归档的历史

2026-11-27 `f13f0a1 rotten file cleanup` 删掉的那批（`03-数据契约.md`、
`设计方案/00-24`、`避坑指南/` 11 个分册、`contracts/P1-P4` 契约文档、
`计划进展/` 整棵树）**不在本区**——它们当时是直接删除，未进归档。
需要时从 git 历史取：`git show f13f0a1^:<path>`。

## 纪律

1. 归档文件**只读**：不修改、不补充、不"修好里面的断链"。
2. 归档文件**不进规范**：`AGENTS.md` 不引用本区内容，`01-架构总览.md` 不链接本区内容。
3. 新文档**不进本区**：新写的一律进 `trajectory_pipeline/docs/`（见 `AGENTS.md` 纪律 1）。
4. 本区的存在**不是**「删掉比归档好」——归档保留了历史原貌与 git 血缘，
   删除则连血缘一起断。

# Hindsight 记忆机制与 Experience Core 借鉴研究

Hindsight 将事实陈述、后台归纳和常用问题的长期摘要分层保存，再按问题检索和推理。对 Experience Core 最有价值的研究方向是来源关联、摘要增量刷新和按用途检索；采用建议仍需与现有发布、验证及待审规则衔接。

研究日期：2026-10-03。对象为 [vectorize-io/hindsight](https://github.com/vectorize-io/hindsight)。本次查看公开一手资料并保存研究笔记；未安装或运行 Hindsight，未向外部发送私人材料，未修改产品代码或任务计划。研究记录和借鉴建议按现有增量记忆收尾规则分别处理。

源码固定在 [f7dd3f4fd7420f7beec60c32c965e5e5cf7be066](https://github.com/vectorize-io/hindsight/commit/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066)，提交时间为 2026-10-02 16:52:39 UTC，即新加坡时间 2026-10-03 00:52:39。官网按研究日的当前页面阅读；网站没有保证这些页面与固定提交完全一致。下面明确区分已查源码、文档描述和研究判断，源码静态核对不等于实机验证。

## 1 结论

**研究判断：最值得借鉴的是“原始事实与派生理解分层、派生内容可追溯、更新失败不越过数据进度”。** Hindsight 把抽取、检索和按需推理拆成 `retain`、`recall`、`reflect` 三个操作；它帮助组织记忆，但模型生成的事实、综合结论和引用仍需按 Experience Core 的发布、验证、待审规则处理。这不是直接替换现有知识库的结论。

现行 README 列出四种记忆：`world` 是外部事实，`experience` 是所属 agent 的经历，`observation` 是后台综合，`mental model` 是围绕指定问题保存的理解文档。`knowledge pages` 是 mental models 的文档化入口。2025-12-14 论文的四个逻辑网络则是 world、experience、opinion、observation，其中 opinion 含主观判断和 confidence；不能把旧 opinion 或旧 entity summary 与现行两种派生内容逐项等同。[固定 README](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/README.md#L277-L358)、[论文 §3.1](https://arxiv.org/html/2512.12818v1#S3.SS1)

## 2 机制

### 2.1 Retain 抽取事实并保留归属和时间

**已查源码：** 默认抽取提示词要求保留事件、人物、背景和理由，并区分 `world` 与内部输出 `assistant`；后者存储时映射成 `experience`。用户说“我修好了故障”是用户的 world 事实，只有 bank 所属 agent 自己做的事才是 experience。因此调用 `context` 应明确说话者，不能用第一人称语法判断归属。事件有 `occurred_start/end`，相对日期以输入 Event Date 解析；只有年份或月份时要求保存整个区间。`mentioned_at` 也来自输入的 `event_date`，不能一概当成系统实际入库时间。[抽取提示与映射](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/retain/fact_extraction.py#L1058-L1118)、[提及时间赋值](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/retain/fact_extraction.py#L2329-L2331)、[角色说明](https://hindsight.vectorize.io/developer/retain#two-types-of-facts)

实体归一使用名称相似度、共现和时间距离的启发式评分；标签实体只做精确匹配。它能处理近似名称，但不能据此保证同名不同人和别名都正确合并。官网明确允许调严阈值以减少误合并。[实体解析实现](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/memories/pg/entity_resolver.py#L1202-L1348)、[实体说明](https://hindsight.vectorize.io/developer/retain#entity-resolution)

**文档及源码共同确认：** mission 可以使文档抽出零条事实，retain 仍成功，但 recall/reflect 无法发现该文档。项目提供 `memory_unit_count` 和 `no_facts` 指标暴露这个结果。研究判断：应分别检查“源文档已保存”和“存在可检索记忆”，不能把调用完成当作记忆完整。[官网零事实边界](https://hindsight.vectorize.io/developer/retain#when-a-mission-excludes-everything-in-a-document)、[结果统计代码](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/retain/orchestrator.py#L489-L508)

### 2.2 Recall 合并四种互补检索

**已查源码：** 检索分语义、关键词、图和时间四路，时间路在存在时间窗口时启用，部分路可配置关闭；“四路”是逻辑策略，不必是四条独立 SQL。普通检索用 RRF 按排名合并，默认 `k=60`，不直接混加不同量纲的原始分数；随后可用 cross-encoder 重排，再按新近性、时间接近度和 observation 支持数调整排序。关键词路的 `native` 后端其实是 PostgreSQL 全文检索，而非严格 BM25。[检索调度](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/search/retrieval.py#L100-L215)、[RRF 实现](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/search/fusion.py#L29-L109)、[重排评分](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/search/reranking.py#L174-L303)、[关键词后端说明](https://hindsight.vectorize.io/developer/retrieval#keyword-search)

**只见文档的预算契约：** `budget` 控制搜索深度，`max_tokens` 控制返回的 memory text，metadata 不计入；若没有任何结果能装入，仍整条返回首位结果。研究判断：它不是客户端完整上下文的硬上限，接入时还需计算 JSON、来源、提示词等开销。[官网 token 策略](https://hindsight.vectorize.io/developer/retrieval#stage-4-token-truncation)

### 2.3 Observation 在后台综合并链接支持事实

**已查源码：** 自动 consolidation 可配置关闭；后台对新事实在相应标签范围内找已有 observations，合并候选后调用 LLM 选择创建、更新、删除。模型调用和 embedding 先完成，写入 actions 与源事实的 `consolidated_at` 在同一事务提交；提交前重查源事实是否被编辑，变化则丢弃本次结果并保留待处理状态。[批次流程](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/consolidation/consolidator.py#L2263-L2355)、[事务与重查](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/consolidation/consolidator.py#L2565-L2657)、[后台配置](https://hindsight.vectorize.io/developer/observations#configuration)

这条路径有一个值得借鉴的特例：找相近 observation 时采用四路轮流取的 `interleave`，跳过 cross-encoder。源码解释其目的是让语义首位的近重复项进入模型上下文，减少错误新建；不能把所有用途都套用普通问答的 RRF 排序。`proof_count` 按去重的支持事实 ID 数量计算，它表示系统关联的记录数，不代表独立来源数量或真实性。删除 observation 的实现也会删除它的 observation history，历史保留并非永久保证。[用途不同的排序](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/consolidation/consolidator.py#L2952-L3044)、[删除历史实现](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/consolidation/consolidator.py#L2913-L2929)

### 2.4 Reflect 按层取证再生成回答

**已查源码：** 默认最多 10 轮工具循环，按启用工具先查 mental models、observations、原始事实，也能展开源 chunk/document。低、中预算找到新鲜且可用的 mental models 时可以提前释放下层强制检索。过早调用 `done` 会受到取证检查；返回的引用 ID 只保留实际检索到的 ID。研究判断：这能约束虚构 ID，但不证明回答中的每句话都被相应证据支持。新鲜度信号也只是变化与积压检测，不是真实性认证。[循环和取证](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/reflect/agent.py#L1087-L1333)、[提前结束检索](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/reflect/agent.py#L1464-L1485)、[ID 过滤](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/reflect/agent.py#L1802-L1805)

### 2.5 Mental model 保存常用问题的派生答案

**文档与源码共同确认：** 使用者定义问题、标签范围和刷新触发方式；读取已保存正文是数据库读取，刷新才调用 reflect。增量模式针对现有结构文档应用编辑操作，数据进度用 `last_memory_seen_at`，而非任务完成的墙钟时间；没有基线或问题变化时改走全量。增量编辑失败会保留旧正文和旧数据进度，并报告失败，防止把只覆盖新事实的候选覆盖完整历史。研究判断：把“何时刷新完成”和“已经处理哪些数据”分开，是可直接学习的数据可靠性设计。[Mental Models 文档](https://hindsight.vectorize.io/developer/mental-models)、[模式与数据窗口](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/memory_engine.py#L17189-L17328)、[失败保护](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/memory_engine.py#L17915-L17933)、[不推进失败进度](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/memory_engine.py#L18117-L18143)

## 3 源码核对范围

源码根目录为 `hindsight-api-slim/hindsight_api/engine/`。本次沿真实关键调用与写入路径读取 `retain/fact_extraction.py`、`retain/orchestrator.py`、`memories/pg/entity_resolver.py`、`memories/pg/recall.py`、`search/retrieval.py`、`search/fusion.py`、`search/reranking.py`、`consolidation/consolidator.py`、`reflect/agent.py`、`reflect/tools.py`、`mental_model_refresh.py` 和 `memory_engine.py` 的相关段落。没有进行全仓审计、运行测试或验证隔离、安全、性能等整体承诺。

## 4 运行依赖与成本

**文档及源码事实：** embedded 和 no Docker 模式仍由 pg0 启动 PostgreSQL，并包含 pgvector；并非纯 Python 内存库或 SQLite 替代物。官网列 Windows x86_64 的 pip/pg0 为支持路径，但本次没有实机安装。安装页写 PostgreSQL 14+，存储页写 15+，最低版本口径存在差异，部署时应按选定版本核对。[安装文档](https://hindsight.vectorize.io/developer/installation#windows)、[存储文档](https://hindsight.vectorize.io/developer/storage#development-with-pg0)

固定源码默认使用 pg0、本地 `BAAI/bge-small-en-v1.5` embedding 和 `cross-encoder/ms-marco-MiniLM-L-6-v2` reranker，并启用 observations。普通 recall 通常不调用生成式 LLM，但仍需向量模型、重排模型及数据库计算；retain 抽取、consolidation、reflect 和 mental-model 刷新会按配置消耗 LLM。不同 observation scope 可分别触发综合，不能用一次 reflect 的 token 代表总成本。[配置默认值](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/config.py#L1089)、[按 scope 综合](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/consolidation/consolidator.py#L1720)

**适用性判断：** 默认 embedding 的官方模型卡标明 English；“能保存中文”不能证明该默认配置的中文近义检索足够好。对我们的中文项目名、数字、否定和时间表达，应使用代表性合成查询验证后再决定模型。当前 recall 默认时间解析器是 `DateparserQueryAnalyzer`，不应把论文旧实现中的 T5 当作当前默认必需依赖。[BAAI 模型卡](https://huggingface.co/BAAI/bge-small-en-v1.5)、[当前解析器初始化](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/memory_engine.py#L2660)

删除 document 已有相关 observations 失效和重新综合路径；mental-model 单条检查也会识别被撤回的来源。不过源码说明批量列表只检查处理进度，可能暂时显示最新而刷新已经排队。**研究判断：** 新鲜度应连同依据版本和处理进度查看，不能作为同步一致或内容正确的保证。[删除传播](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/memory_engine.py#L10676)、[批量新鲜度边界](https://github.com/vectorize-io/hindsight/blob/f7dd3f4fd7420f7beec60c32c965e5e5cf7be066/hindsight-api-slim/hindsight_api/engine/memory_engine.py#L20086)

## 5 评测证据的口径

公开分数值得参考，但对应版本、模型和评分方式不同；下面均为作者或公开结果文件的记录，本次没有复跑。

| 记录 | 数据与分数 | 模型及范围 |
| --- | --- | --- |
| 2025-12-14 论文 v1 | LongMemEval S，500 问，最高 91.4%；LoCoMo 89.61% | Gemini-3 Pro 生成答案，检索和裁判用 GPT-OSS-120B；竞品基线采用其他报告，未统一复跑。[论文 §7](https://arxiv.org/html/2512.12818v1#S7) |
| 2026-03-23 官方说明 | LongMemEval 94.6%，LoCoMo 92.0% | v0.4.19、single-query；论文使用 v0.1.0，不能混为同一轮。[官方说明](https://hindsight.vectorize.io/blog/2026/03/23/agent-memory-benchmark#hindsight-on-the-new-baseline) |
| 本次所查 AMB 公开结果 | 473/500；1417/1540 | Gemini-3.1 Pro Preview 回答、Gemini-2.5 Flash Lite 裁判，`mode=rag`、`oracle=false`；这是文件核对，不是独立复现。[固定结果清单](https://github.com/vectorize-io/agent-memory-benchmark/blob/f618ed7b1f0eb9cad7b42e876f91a42f0eadb150/results-manifest.json)、[LongMemEval 结果](https://raw.githubusercontent.com/vectorize-io/agent-memory-benchmark/f618ed7b1f0eb9cad7b42e876f91a42f0eadb150/outputs/longmemeval/hindsight/rag/s.json.gz)、[LoCoMo 结果](https://raw.githubusercontent.com/vectorize-io/agent-memory-benchmark/f618ed7b1f0eb9cad7b42e876f91a42f0eadb150/outputs/locomo/locomo-hindsight/rag/locomo10.json.gz) |

论文的 LongMemEval 竞品分数沿用 GPT-4o 裁判，Hindsight 用 GPT-OSS-120B，比较条件并不一致。ACL demo 的 Limitations 明确英语评测、抽取错误传播及观点置信度缺少用户研究；它没有提供新的中文可靠性实验。作者称合作方复现，本次没有找到可核查的独立运行报告，因此不写成独立审计证实。[论文实验设置](https://arxiv.org/html/2512.12818v1#S7.SS3)、[ACL 论文页 280–282](https://aclanthology.org/2026.acl-demo.27.pdf#page=6)

AMB 的 LoCoMo loader 使用 10 段多会话对话并跳过 adversarial 类别；LongMemEval 包含单会话、多会话、偏好、时间推理和知识更新任务。**研究判断：** 这些分数支持长期对话问答的价值，不能替代发布权限、来源链、修订竞争、中文检索或日程可靠性验收。[LoCoMo loader](https://github.com/vectorize-io/agent-memory-benchmark/blob/f618ed7b1f0eb9cad7b42e876f91a42f0eadb150/src/memory_bench/dataset/locomo.py#L4)、[LongMemEval loader](https://github.com/vectorize-io/agent-memory-benchmark/blob/f618ed7b1f0eb9cad7b42e876f91a42f0eadb150/src/memory_bench/dataset/longmemeval.py#L21)

## 6 与 Experience Core 的对照

以下为本报告的借鉴建议，尚未成为产品决定。现有定义以 [术语表](../../CONTEXT.md)、[经验库方案 §3–6](../../Human_AI_Shared_Core_Codex_Handoff_v0.3.md) 和 [共享知识 CLI 契约](../KNOWLEDGE_CLI_CONTRACT.md) 为准。

| 可借鉴机制 | Experience Core 已有基础 | 建议衔接方式 |
| --- | --- | --- |
| 事实与派生理解分层 | 源材料、备忘、知识、来源链分开；发布与验证独立 | 保留源材料和确切来源修订；生成的关联或综合结论进入既有候选闭环。`world` 类型只表示陈述归属，不赋予已验证状态。 |
| 支持事实与来源引用 | 原文定位、源版本、派生链；重复转述不算新证据 | 按原始经历与来源链识别重复，而非仅计支持 UUID；综合正文应能逐项指出依据及未验证标记。 |
| Mental-model 增量刷新 | 有限 personal 简介及按 ID/修订加载正文 | 若扩展长期摘要，明确它是正式资产的派生投影，记录依据修订和已处理进度；失败保留旧完整正文，来源被更正后标明需要刷新。 |
| 多路检索与按用途排序 | 当前共用 CLI 是标题、摘要、标签的字面子串检索 | 后续混合检索先处理中文近义表达、精确 ID/参数及时间条件；问答排序和重复项匹配分别评价，不能只看搜索结果是否非空。 |
| 搜索预算与返回预算分开 | profile/index 以完整 UTF-8 JSON 的 8192 字节为预算 | 保留完整响应和调用上下文的预算；候选数量、关系扩展和重排计算另行设界，不把 Hindsight 的 memory-text token 数视为最终请求上限。 |

这次 H3 审核发现“最新候选只写增量，发布全文替换后缺少旧长期信息”，对应 §2.5 的刷新保护；H5 的“修复方 pass 与独立验收结论分开”，对应陈述归属、来源版本和证据层级。两者都是当前问题的对照例，不据此宣布 Hindsight 已解决我们的审核需求。相关材料为本机私有审核记录 `<EXPERIENCE_CORE_HOME>/data/knowledge/imports/<local-review-note.txt>`。

## 7 建议的采用顺序

**研究建议：** 优先学习来源关联、处理进度及刷新失败保护；其次验证中文混合检索，完整自动反思和图遍历再按实际缺口决定。它们支持未来经验库能力，不新增 A1 日程交付的前置条件。[任务计划 §2、§4](../TASK_PLAN.md) 已将完整语义知识库、图谱和完整规则优化后置。

如果以后验证借鉴效果，可先构造一小组合成材料：同一事件的多个摘要、同名不同人、历史决定与后续更正、只有自测 pass 的提交、没有可确认答案的问题，以及来源被撤回后的旧摘要。分别检查能否找到依据、是否错误合并、是否把派生结论当事实、更新失败是否保住旧完整正文。这是拟议验证入口，当前未创建实验或运行模型。

本次形成研究笔记和待审的适配建议；没有采纳新依赖、迁移数据库或改变自动发布规则。

## 8 主要来源

采用官方 [Retain](https://hindsight.vectorize.io/developer/retain)、[Recall](https://hindsight.vectorize.io/developer/retrieval)、[Reflect](https://hindsight.vectorize.io/developer/reflect)、[Observations](https://hindsight.vectorize.io/developer/observations)、[Mental Models](https://hindsight.vectorize.io/developer/mental-models)，固定提交源码以及 [Hindsight 论文 v1](https://arxiv.org/abs/2512.12818v1)。论文的实验结论属于作者报告，本次没有独立复现；现行产品行为以相应日期的文档和固定源码分别说明。

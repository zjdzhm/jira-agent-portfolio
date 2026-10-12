# Jira Agent v5.4.1

这是在 v5.4 基础上的稳定性修正版。核心结构保持简单：

- `search_jira`：唯一 Jira 检索入口；
- `verify_search_results`：仅在需要精确相关集合时，对已有 working set 做逐条 LLM Judge；
- `rehydrate_search_context`：不改变结果集，只把历史集合重新加载到 Runtime；
- 完整 Jira 正文只进入临时 Runtime，不写入 ToolMessage 或长期 memory。

## 1. 本次修复的运行时崩溃

v5.4 在 Adaptive Boundary 阶段使用 Judge：

```text
Hybrid Retrieval
  -> AdaptiveBoundaryEstimator
  -> LLMVerifier.judge()
```

某次模型结构化输出返回 `None` 时，旧代码直接访问：

```python
raw.judgements
```

因此会报：

```text
AttributeError: 'NoneType' object has no attribute 'judgements'
```

v5.4.1 改为：

1. 对 Judge 结构化输出做类型校验；
2. `None` / 非法结构化结果会按 `MODEL_MAX_RETRIES` 重试；
3. 重试仍失败时，该窗口/批次按 `uncertain` fail-open；
4. Adaptive 搜索不会因为一次 Judge 格式异常而崩溃。

`judge_many()` 同样处理 `None`、非法结构化输出和批处理异常。

## 2. BM25 与向量检索重新使用同一个 Query

不再进行 BM25 专用同义词扩展，也不再为 BM25 / Dense 维护两套查询。

例如用户查询：

```text
虚焊漏检
```

Planner 得到：

```text
semantic_query = 虚焊漏检
```

随后：

```text
BM25 query  = 虚焊漏检
Dense query = 虚焊漏检
```

用户查询“连锡”时，两路都使用“连锡”。

业务规则“漏报/漏检/未检出在相关性判断时可视为等价表达”只写在 Judge Prompt 中，不改写检索 Query，不引入 `MISS` 人工词。

Debug 的 Retrieval 现在只保留一个：

```json
"query": "虚焊漏检"
```

并分别记录 BM25 / Vector 的命中统计。

## 3. Query Planner 也增加 fail-safe

Planner 正常情况下仍由模型生成结构化 `QueryPlan`。

如果模型结构化输出异常或返回空值，不再让整条链路崩溃，而是退化为：

```text
semantic_query = 原始 user_query
```

因此至少仍可以按用户原查询执行 Hybrid Retrieval。

## 4. Adaptive 搜索保持原有目的

默认 `verification=adaptive`：

```text
用户 Query
  -> Planner
  -> Structured Filter
  -> BM25 + Dense（同一个 semantic_query）
  -> Weighted Fusion
  -> Adaptive Boundary Judge
  -> Working Set
  -> Main Agent 分析
```

Adaptive Boundary 只抽取少量 midpoint windows 给 Judge，用来估计相关性边界，避免把所有候选逐条送模型。

`adaptive_working_set` 是高相关候选集合，不代表逐条验证后的精确全集。

## 5. 精确逐条验证仍是独立工具

`verify_search_results(search_id)` 只负责：

```text
已有 working set
  -> Judge batch
  -> 每个 issue 独立 judgement
  -> relevant / uncertain / irrelevant
  -> 原 SearchRecord 原地升级
```

它不会重新进行 BM25 / Dense 检索，也不会增加新的业务查询条件。

Main Agent Prompt 约束：只有用户明确要求类似以下内容时才调用：

```text
到底有多少条？
给我准确数量
准确统计分布/占比
把真正相关的全部筛出来
逐条确认这批 Jira
```

普通：

```text
查询一下
分析一下
看看有哪些问题
找一些相关工单
做趋势归纳
```

不应自动触发逐条 full Judge。

## 6. Structured Session State

聊天摘要不承担 Search 路由的唯一责任。程序维护：

```text
active_search_id
active_source_search_id
active_query
active_selection_semantics
last_search_id
last_filter_dimension
last_filter_value
recent_search_ids
```

例如：

```text
连锡
  -> 漏报
      -> 深圳硬姐
      -> 深圳金博轩
```

同一维度的“硬姐 -> 金博轩”应回到共同父集合生成 sibling，而不是在硬姐子集继续过滤。

## 7. 多 Search Runtime Context

`RuntimeWorkspace.loaded_searches` 可以在同一用户 turn 中同时保留多个重新加载的结果集。

例如：

```text
硬姐 8 条
金博轩 3 条
```

Runtime 会同时提供两个 context，并给出：

```text
combinedRecordCountNotDeduplicated = 11
uniqueIssueCountAcrossLoadedSearches = 11   # 如果没有重叠
```

## 8. 记忆与证据优先级

长期分析记忆不能覆盖当前程序事实。冲突时按：

```text
1. 当前 Runtime Jira 原始内容
2. 当前 Runtime deterministic aggregates
3. SearchRecord / Tool receipt
4. Structured Session State
5. 当前用户消息
6. Conversation history / short-term summary 中旧 Assistant 回答
7. Analytical long-term memory
```

Analytical Memory 只表示“之前模型分析过什么”，需要重新作为事实使用时应优先 rehydrate/search。

## 9. 安装

Python 3.10+：

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
pip install -e .
copy .env.example .env
```

编辑 `.env`：

```env
MODEL_API_KEY=your_api_key
MODEL_BASE_URL=https://llm-api.sailyond.com/v1
EMBEDDING_MODEL_NAME=Qwen/Qwen3-Embedding-0.6B
JIRA_JSON_PATH=./jira_issues_cleaned.json
```

运行：

```powershell
jira-agent --thread-id test-v541 --verification-mode adaptive --debug
```

建议新建 thread-id，避免旧版本 checkpoint / memory 干扰回归。

## 10. 推荐回归

### 普通检索

```text
帮我检索连锡相关jira
```

Debug 应看到：

```text
query = 连锡
bm25_applied = true
vector_applied = true
```

随后进入 Adaptive Boundary；即使 Judge 某次结构化输出为空，也不应再崩溃。

### 自然短语检索

```text
帮我查询虚焊漏检的工单并分析
```

检索 Query 应保持：

```text
虚焊漏检
```

BM25 与 Vector 使用同一个 Query，不出现 `MISS`，不出现 BM25 专用变体。

### 精确需求

```text
虚焊漏检到底有多少条？这些相关数据主要分布在哪些现场和设备？
```

Main Agent 可以先 `search_jira` 获得 Adaptive working set，再根据明确精确需求调用 `verify_search_results`。

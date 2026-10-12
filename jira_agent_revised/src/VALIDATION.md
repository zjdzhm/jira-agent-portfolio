# Validation - Jira Agent v5.4.1

## 已执行静态检查

- `python -m compileall -q jira_agent`：通过。
- 8 个 `@tool` 函数均存在 docstring：通过。
- Python 源码超过 120 字符的代码行：0。

## Retrieval 结构检查

v5.4.1 不再使用：

```text
BM25 query variants
Dense 独立 query rewrite
MISS query rewrite
```

`HybridRetrievalService.rank(query, candidates)` 将同一个 `query` 同时传给：

```text
_bm25_search(query, candidates)
_dense_search(query, candidates)
```

`RetrievalStats` 只保存一个 `query` 字段。

## Judge None 输出回归

在没有项目完整 LangChain 依赖的生成环境中，使用轻量 stub 构造 `LLMVerifier`，让模拟 chain：

```text
invoke() -> None
batch()  -> [None, ...]
```

验证结果：

```text
judge()      -> 每条 uncertain，不抛异常
judge_many() -> 每条 uncertain，不抛异常
```

测试通过：`NONE_STRUCTURED_OUTPUT_FAIL_OPEN_PASS`。

这覆盖了用户实际 traceback 中：

```text
AttributeError: 'NoneType' object has no attribute 'judgements'
```

对应的失败模式。

## 运行环境限制

当前生成容器没有安装项目完整的 LangChain / LangGraph 依赖，也没有用户的模型 API Key，因此没有伪造真实模型端到端结果。Embedding 与语言模型均通过兼容 OpenAI 的远程 API 调用，不再依赖本地模型文件。

用户本机应回归：

```powershell
jira-agent --thread-id test-v541 --verification-mode adaptive --debug
```

首个测试建议：

```text
帮我检索连锡相关jira
```

重点确认 Adaptive Boundary 阶段不再因 Judge 返回空结构化结果而崩溃。

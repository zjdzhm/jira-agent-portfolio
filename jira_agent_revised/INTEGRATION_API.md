# Jira 历史检索内部接口（本地测试）

此服务只属于 `jira_agent_revised`，不修改、不启动 `jira-agent-test`。它是独立进程，
不会把认证接口挂到现有 Web UI。数据来源是本项目 `JIRA_JSON_PATH` 指向的本地 Jira 快照，
不是实时 Jira API；快照更新需要按原项目流程重新生成/重启后端。

## 流程和边界

自然语言语义查询执行一次 Planner → 结构化过滤 → BM25/向量混合召回 →
自适应边界探测 → 对**同一批边界候选**逐条 Judge。只把 `relevant` 放入最终结果；
`uncertain` 和 `irrelevant` 保留在审核记录，不混进相关结果。
返回的 `verification_input_count` 是边界候选数量，`verified_relevant_count`
是候选内模型判定相关数量，**不是全库人工标注的精确相关总数**。

纯结构化条件（例如精确 issueKey，Planner 没有语义条件）保持确定性字段过滤，
不强行用相似度截断精确命中；这种任务的 `verification_method` 是
`structured_exact`，并未运行语义边界/逐条 Judge。这一例外防止精确编号被漏掉。

本项目的 Agent 在服务内直接生成 `answer`，接入方应原样发送，不再交给另一个模型改写。
为了控制模型上下文，分析只取所有已验证相关工单的确定性聚合统计与前 16 条样本；
完整相关结果从 `/issues` 或 CSV 取，不能把样本当成全量进行根因比例推断。

`/issues` 和 CSV 使用 `search.json` 中的入选 issueKey 定位结果，
业务字段则通过 Repository 从 `JIRA_JSON_PATH` 对应的原始 Jira 快照重新取回；CSV 包含
事项基础字段、人员、时间、描述、评论，并只额外保留 Judge 的 `reason`；排名、标签、
分数和 evidence 不导出，也不把 `search.json` 的精简摘要当作原始事项内容。

查询回答生成后任务立即标记为 `completed`，调用方可以先发送回答和 CSV。长期分析
`memory.json` 由独立后台执行器继续生成；生成失败不会把已完成的检索改成失败。
后续直连查询会读取同一 thread 最近的分析 memory、确定性搜索目录与结构化 session state，
仅作为低优先级会话上下文；本轮验证结果和聚合统计始终优先。

## 启动

在 `jira_agent_revised` 目录使用已安装 `src/requirements.txt` 的 Python 环境，
并确保此项目 `src` 已安装为可导入包（例如 `python -m pip install -e .`）。
在本项目 `.env` 增加一个新的随机密钥（不要提交或发送给别人）：

```dotenv
JIRA_REVISED_API_KEY=<至少16位的随机字符串>
JIRA_REVISED_API_HOST=127.0.0.1
JIRA_REVISED_API_PORT=8765
JIRA_REVISED_RUNTIME_DIR=./runtime
```

然后运行：

```powershell
python -m jira_agent_revised.integration_api_main
```

默认只监听本机 `127.0.0.1:8765`。未来如果由 Docker 中的客户端调用，
需另行考虑监听地址、Windows 防火墙和密钥保管；本阶段不开放网络。
只运行一个服务进程，任务在 SQLite 中保存；服务重启时未完成的任务标记为
`failed/service_restarted`，调用方可以重新提交。

## 接口契约

除 `GET /health` 外均须传 HTTP Header `X-API-Key: <上述密钥>`。

| 方法与路径 | 用途 |
| --- | --- |
| `POST /api/v1/query-jobs` | 提交查询，返回 HTTP 202、`job_id`、`queued` |
| `GET /api/v1/query-jobs/{job_id}` | 轮询 `queued/running/completed/failed`；完成后 `result.answer`、`result.search_id`、`result.statistics` |
| `GET /api/v1/query-jobs/{job_id}/issues?offset=0&limit=100` | 相关工单分页；从原始快照回取业务字段，并只附加 Judge reason |
| `GET /api/v1/query-jobs/{job_id}/reviewed?offset=0&limit=100` | 边界候选审核信息，包括不确定/不相关 |
| `GET /api/v1/query-jobs/{job_id}/export.csv` | 所有相关工单原始业务字段及 Judge reason 的 UTF-8 CSV，带 Excel BOM 和公式注入保护 |

提交 JSON 示例：

```json
{"thread_id":"feishu-chat-test-001","query":"虚焊未检出","source_search_id":null}
```

`source_search_id` 可指定同一 `thread_id` 里上一次查询结果，让新问题只在该结果集内检索；
不传则从全量本地快照检索。`thread_id` 建议对每个飞书会话稳定且唯一，
只允许字母、数字、点、下划线、冒号和连字符，最长 120 字符。
任务未完成时访问结果接口返回 409；不存在的任务返回 404；密钥错误返回 401。

本阶段没有飞书多维表格创建、文件上传或 `jira-agent-test` 路由修改，也没有
删除历史 thread 的接口。只有审核通过并明确要求下一阶段时才改动对接方。

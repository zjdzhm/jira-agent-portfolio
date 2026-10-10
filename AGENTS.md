# Agent 模块（LLM 多轮对话）开发文档

> 本文件描述 `src/agent/` 的职责、架构、工具、状态管理与约定，供后续开发参考。
> 面向的实体：Jira Agent 机器人在飞书中的「@机器人 / 私聊多轮对话」能力。

## 1. 模块定位

`src/agent/` 是机器人的 **LLM Agent** 部分：用户 @机器人 或私聊时，由 LLM 驱动多轮对话，
通过「工具调用（function calling）」操作 Jira 与飞书，达到**查询 / 评论 / 流转 / 创建事项**的目的。

与消息通知链路（feishu-ws → Redis 队列 → feishu-worker/jira-worker 的 `BotHandlers`）解耦：
Agent 本身是 `BotHandlers.on_message` 的一个分支，仅在 `agent_enabled && (被@ || 私聊)` 时进入。

### 关键约定
- **触发条件**：`AGENT_ENABLED=true` 且已配置 `LLM_API_URL`；@机器人 或 `p2p`/`ou_` 私聊才进入 Agent，否则走关键词匹配。
- **纯 Issue Key**（`^[A-Z]+-\d+$`）不经过 LLM，直接返回卡片（省时省 token）。
- **回复风格**：纯文本，不用 Markdown 标记，可用 emoji 和换行（飞书消息展示空间有限）。
- **写操作前置确认**：流转 / 加评论 / 创建 前必须先向用户确认。

## 2. 架构与数据流

```
用户消息 (@bot / 私聊)
      │  BotHandlers.on_message
      ▼
Agent.run(user_message, sender_open_id, chat_id)
      │  ├─ 会话清理命令（/clear、/新对话…）→ 清 session + create_flow
      │  └─ 循环（最多 agent_max_iterations 轮）:
      │        LLMClient.chat(messages, tools)  ──► 无 tool_calls → 发送终回复，结束
      │              │  有 tool_calls
      │              ▼
      │        ToolRegistry.execute(name, args, context)  → 结果回传 LLM
      │              │  同时 _track_create_flow() 维护「未完成创建」状态
      ▼
SessionManager 持久化会话历史到 Redis（agent:session:{open_id}:{chat_id}, TTL 7 天）
```

### 组件
| 文件 | 职责 |
|---|---|
| `agent.py` | 编排器：LLM↔工具循环、会话清理、创建流程状态埋点 |
| `llm_client.py` | OpenAI-compatible 异步客户端（aiohttp），模型/超时/tool_call 解析 |
| `session.py` | `SessionManager` 会话历史 + `CreateFlowManager` 未完成创建状态 |
| `tool_registry.py` | 装饰器式工具注册，从签名+docstring 推断 JSON Schema，含模块级单例 `registry` |
| `attachments.py` | 按声明大小规划附件，并负责有上限的流式下载、Jira 上传与临时文件清理 |
| `tools/jira_tools.py` | Jira 查询/评论/流转/创建 工具集 |
| `tools/feishu_tools.py` | 飞书群历史消息（讨论汇总 / 附件）工具集 |

### 注入依赖（Agent 构造）
`feishu_client`、`jira_client`、`site_config`、`user_mapper`、`resolve_jira_username`（open_id → Jira 用户名）、
`session_manager`、`create_flow_manager`。这些在工具调用时以 `**context` 注入给每个工具：
`{jira_client, feishu_client, user_name, open_id, chat_id, site_config, config}`。

## 3. 工具清单（`ToolRegistry` 注册）

### Jira 工具（`tools/jira_tools.py`）
| 工具 | 说明 | 依赖 |
|---|---|---|
| `search_issues` | 按 JQL 或自然语言搜索 | 非 JQL 自动转 `summary ~ "..."` |
| `get_issue` / `get_issue_status` | 事项详情 / 快速状态 | 用 `get_issue_fields`（fields 字典无 envelope） |
| `get_my_issues` | 当前用户事项，按 updated 倒序 | 需 `user_name` |
| `get_issue_comments` | 评论列表 | |
| `add_comment` | 以当前用户加评论 | 需 `user_name`，写操作须先确认 |
| `get_transitions` / `transition_issue` | 查询 / 执行状态流转 | 按名称匹配流转，写操作 |
| `list_projects` | 用户可访问项目 | |
| `get_create_metadata` | 项目创建字段元数据（必填字段/枚举/级联/描述模板） | **创建流程第一步** |
| `create_issue` | 创建事项 + 上传群消息附件 | 需 `user_name`；未指定经办人默认提交人 |
| `prepare_issue_material_upload` | 为已有事项准备 Nextcloud 材料目录 | “上传文件”明确指令；可使用当前会话最近创建的事项 |

### 飞书工具（`tools/feishu_tools.py`）
| 工具 | 说明 |
|---|---|
| `get_chat_history` | 拉取当前群最近 N 分钟（默认 60）成员讨论，解析 text/post/rich_text，过滤系统消息与机器人自身消息；图片/文件消息返回 `attachments`（供创建事项上传） |

### 工具 Schema
- 通过 `@registry.register(name, description, parameters=...)`；不传 `parameters` 时从函数签名+docstring 推断。
- `**context` 参数在推断时被跳过。
- 返回统一包装：成功 `{"result": ...}`，执行异常 `{"error": "..."}`；工具内部错误返回 `{"result": {"error": ...}}`。

## 4. 会话与「未完成创建」状态

### 会话历史（`SessionManager`）
- Redis key `agent:session:{open_id}:{chat_id}`，值为主叫消息列表（去掉 system），最多 `MAX_MESSAGES=20` 条，TTL `AGENT_SESSION_TTL`（默认 7 天）。
- `/clear`、`/新对话`、`新对话`、`清除对话`、`重置对话` → 清会话并开启新对话。

### 未完成创建（`CreateFlowManager`，`session.py`）
用户发起创建但中途离开未完成时，记录状态供每晚提醒。

- Redis key `create_flow:{open_id}:{chat_id}`，值 JSON：
  ```
  {open_id, chat_id, project_key, status: "in_progress"|"created",
   started_at, reminded_date?, created_at?, issue_key?}
  ```
- 埋点规则（`agent.py._track_create_flow`）：
  - 调用 `get_create_metadata` → `start()` 标记 `in_progress`，并清除旧的 `reminded_date`（有新进展后再进入创建流程可再次提醒）。
  - 调用 `create_issue` **成功**（外层无 `error` 且内层 `result` 无 `error`）→ `complete()` 标记 `created`。
  - `/新对话` 等清理命令 → `clear()` 删除状态。
- 扫描（`list_pending` / `mark_reminded` / `acquire_scan_lock`）：仅供每晚定时任务使用。

## 5. 每晚「未完成创建」提醒

- 载体：**feishu-worker 的报告调度器**（`src/services/feishu_worker.py` 的 `ReportScheduler`），
  遗留单体型 `feishu_bot_main.py` 保持同步实现。
- 触发：`ReportScheduler._register_create_reminder()` 在 `start()` 时注册 cron job，
  时间取 `CREATE_REMINDER_TIME`（默认 `20:00`），时区 `REPORT_TIMEZONE`（默认 Asia/Shanghai）。
- 行为（`_scan_unfinished_creations`）：
  - 用 `acquire_scan_lock(日期)` 每日 Redis 锁防多 worker 重复。
  - 扫描 `list_pending()`，对每个 `in_progress` 且该用户`reminded_date != 今天`的会话，**私信**发起用户（`send_text(open_id, receive_id_type="open_id")`），再 `mark_reminded(今天)`。
  - 同一未完成创建每天只提醒一次；用户继续补充（重新进入创建流程）后下次可再提醒。
- 开关/配置：`CREATE_REMINDER_ENABLED`（默认 true）、`CREATE_REMINDER_TIME`（默认 `20:00`）。

## 6. 配置项（`config.py::AgentConfig` + `.env`）

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `LLM_API_URL` | （空，不配则禁用 Agent）| OpenAI-compatible `/v1/chat/completions` 端点 |
| `LLM_API_KEY` | （空） | LLM 密钥 |
| `LLM_MODEL` | `gpt-4o` | 模型名 |
| `LLM_TIMEOUT` | `60` | 请求超时（秒） |
| `LLM_MAX_TOKENS` | `2048` | 单次响应最大 token |
| `AGENT_ENABLED` | `true` | Agent 总开关 |
| `AGENT_SESSION_TTL` | `604800` | 会话 TTL（秒，7 天） |
| `AGENT_MAX_ITERATIONS` | `5` | LLM↔工具最大循环轮次 |
| `CREATE_REMINDER_ENABLED` | `true` | 未完成创建每晚提醒开关 |
| `CREATE_REMINDER_TIME` | `20:00` | 提醒时间（Asia/Shanghai） |
| `JIRA_ATTACHMENT_MAX_MB` | `10` | 严格附件分流边界：小于该值进 Jira，达到该值转入 Nextcloud 材料目录 |

## 7. 附件上传（创建事项时）

- LLM 把 `get_chat_history` 返回的 `attachments`（`{type, message_id, file_key}`）原样传给 `create_issue`。
- **按 `file_key` 去重**：同一文件（飞书全局唯一 `file_key`）只下载+上传一次。
- **大小分流**：声明大小有效且 `>= JIRA_ATTACHMENT_MAX_MB` 时不发起整文件下载，事项创建后进入 Redis 后台转存队列；小于该值时直接流式落临时文件并上传 Jira Attachments；大小缺失/无效时仍使用响应头与严格字节上限进行受限下载。
- **消息文件下载**：独立消息文件不超过 100MiB 时直接流式下载，超过时使用 HTTP Range；大小未知或声明不准时依据实际响应切换。文件夹作为一个材料整体上传 Nextcloud，内部文件直接下载且不按 10MiB/100MiB 再次分流，仅在飞书返回下载大小限制时切换 HTTP Range。目录按实际条目递归遍历，缺少子项列表时继续查询子目录，不用 `all_count` 或 `children_count` 阻止下载。
- **Jira 大小拒绝降级**：达到 10MB 的文件不尝试上传 Jira，直接转入 Nextcloud；小附件若遇到普通网络、权限或服务错误，只记录失败，不错误声称已生成网盘链接。
- **主动上传入口**：用户发送“上传文件 [Jira 编号]”时直接调用 `prepare_issue_material_upload`；未传编号时使用当前会话最近创建成功的事项。
- **大附件确认**：首次预览只展示文件名。确认创建后，系统先返回 Jira 编号与后台任务编号；后台按上述下载规则读取飞书文件，再按 32MiB 上传分片转存到绑定现场的 `jira-{编号}` 目录，每片写 Redis 检查点。成功后自动把内部链接写入 description 并通知原群；失败会自动重试 3 次，最终失败仅保留任务状态并通知原群。
- **无附件评论**：所有成功下载的 `<10MB` 文件只进入 Jira Attachments，不额外写评论。
- 结果区分 `attachments_uploaded` / `attachments_failed` / `attachments_skipped`，LLM 据实告知用户。
- 附件上传失败不阻塞事项创建。

## 8. 开发约定

- **新增工具**：在 `tools/*.py` 用 `@registry.register` 注册；确保 `src/agent/tools` 被 import 以触发注册（`handlers.py` 里 `import feishu_tools, jira_tools  # noqa`）。
- **依赖注入**：工具从 `**context` 取 `jira_client` / `feishu_client` / `user_name` 等，不要自行 new 客户端。
- **以用户权限操作**：所有 Jira 写操作/查询都走 `jira_client`（内部经 plugin 以 `user_name` 身份），或用 Jira REST。
- **写操作**（评论/流转/创建）在系统提示中要求先向用户确认。
- **枚举字段**：带 `allowedValues` 必须列出选项让用户选，禁止盲填/编造；级联字段用「父级 / 子级」。
- **状态埋点**：创建流程相关的工具名若变更，需同步更新 `agent.py` 顶部的 `_CREATE_START_TOOLS` / `_CREATE_DONE_TOOLS`。

## 9. 测试

- `tests/agent/` 覆盖：`test_agent`（编排）、`test_agent_e2e`、`test_agent_create_flow`（未完成创建埋点）、
  `test_create_flow`（状态管理）、`test_feishu_tools`、`test_jira_tools`、`test_llm_client`、`test_session`、`test_tool_registry`。
- Redis 相关用 FakeRedis / MagicMock（项目未引入 fakeredis）。
- 运行：`python -m pytest -q`（全量）。

## 10. 历史演进（git 摘要）

- `2110347` LLM Agent 多轮对话能力（基础搭建）
- `6439dd8` 纯 Jira KEY 消息直接返回卡片，不经过 LLM
- `133f73c` Agent 支持创建 Jira 事项（Plugin /create + 创建元数据）
- `0e5fc68` 创建事项支持绑定群推荐现场与默认经办人
- `e308bdf` 新任务创建私信通知经办人
- `5fc05e8` 创建事项引导按描述预填模板补充
- `ec3efe9` Agent 拉取群历史消息汇总讨论并创建事项（`get_chat_history`）
- `86f9b06` 群消息图片/文件随创建的事项上传为附件
- `80edd80` 未完成创建每晚定时私信提醒（CreateFlowManager + 调度器扫描）
- `41ae897` 附件按 file_key 去重并校验大小上限

# Jira Agent 🤖

飞书-Jira 消息互通机器人。通过 WebSocket 长连接接收飞书事件，通过 HTTP Webhook 接收 Jira 事件，实现双向消息互通。

## 架构

```
┌──────────────────────────────────────────────────────────────────┐
│                      Kubernetes 集群                              │
│                                                                  │
│  ┌────────────────────┐     ┌──────────────────────────────┐    │
│  │ feishu-ws          │     │ feishu-worker                │    │
│  │ (replicas: 1)      │     │ (replicas: 1+)              │    │
│  │                    │     │                              │    │
│  │ ←→ 飞书 WS 网关    │     │ 消息处理 + 报告调度器        │    │
│  │ 接收事件 → 放入队列 │     │ 从队列读取并处理              │    │
│  └────────┬───────────┘     └──────────────┬───────────────┘    │
│           │                                │                    │
│           │    ┌──────────────────────┐    │                    │
│           └───→│  Redis (AOF)         │←───┘                    │
│                │  • 消息队列           │                         │
│                │  • 去重+映射+配置     │                         │
│                └──────────────────────┘                         │
│                                                                  │
│  ┌──────────────────────────────────────────────────────────┐   │
│  │ jira-webhook (replicas: 2~3)                             │   │
│  │ ← Jira Webhook / 处理事件通知 / + 管理 API               │   │
│  └──────────────────────────────────────────────────────────┘   │
└──────────────────────────────────────────────────────────────────┘
```

## 功能

### 🔄 实时通知
- Jira 事项创建/更新 → 自动推送到对应飞书群
- 评论创建 → 通知相关人员
- 站点感知路由（按"现场"字段分发到不同群）

### 🃏 卡片交互
- 在群里 @Bot 发送 Issue Key 查看事项卡片
- 点击按钮：查看详情、添加评论、刷新
- 支持多个现场群独立管理

### 我的事项

点击机器人菜单“我的 Jira”，或询问机器人“我的事项”，默认展示本人经办的未解决事项。
待现场验证仍列入未解决，其余按 Jira 状态类别区分；群内查询限定绑定项目，私聊查询本人可见项目。
卡片按 P0～P4 排序，同优先级按最近更新时间排序，兼容 Highest～Lowest，其他优先级排在后面。
每张卡片最多展示 20 条并显示实际总数；点击工单编号打开 Jira，点击“详情”在飞书查看。
底部始终显示“查看未解决”“查看已解决”和“在 Jira 中查看全部”，打开对应的 Jira 筛选页面，网页排序使用 Jira 自身的优先级顺序。
也可直接询问机器人“我的已解决事项”或“我的全部事项”，由模型选择相应查询范围。

### 搜索 Jira

点击菜单“搜索Jira”，在卡片中填写 Jira 编号或标题关键词，再点击“确认查询”。
编号不区分大小写；标题支持多个空白分隔的关键词，需同时匹配，最多输入 200 个字符。
查询实时访问 Jira，使用操作者的 Jira 权限，不依赖历史搜索 JSON 或大模型；标题匹配遵循 Jira 的分词索引。
结果最多展示 20 条并显示总数，可点击“在 Jira 中查看全部”查看其余匹配项。
点击“关联事项”查询该事项在 Jira 中已建立的直接链接；父子任务、关系类型和方向暂未展示。
无结果时明确提示，不回退到现场最近更新列表；可以在原输入卡片中更换关键词或重试。
上线需同时更新 `feishu-ws` 和 `feishu-worker` 镜像，并在飞书应用中启用 `card.action.trigger` 卡片回调。
上线验收：编号、中文标题、连续换词提交，以及现有 Jira 插件的 `linkedIssues()` 查询。

### 📊 每日汇总报告
- 定时通过 JQL 查询并生成统计卡片
- 支持 cron 表达式配置执行时间
- 可发送到群聊或指定用户

### 对话建单的字段处理

创建元数据按项目和问题类型读取全部分页，保留可选字段、字段 ID、必填标记、选项和默认值。
完整工具调用及结果随当前用户、当前群的会话保存，历史裁剪不会拆开工具调用与结果。
建单只追问缺失或无效的必填字段；可选项未提供就略过，已提供则按真实字段 ID 提交，不额外确认。
描述模板中的设备 SN、图片、数据路径不作为独立必填项。用户确认后，程序在下载附件前检查必填项，
一次返回缺失项及已知选项错误；可选值交给 Jira 最终校验，失败时如实返回。

### 已有工单补充材料

在现场群发送：`@机器人 给 SMTAOITS-70 补充材料，读取最近 2 小时的群文件`。
未指定时间默认最近 60 分钟，沿用群历史读取能力，收集所有成员的附件，不限制扩展名。

机器人展示工单、目标目录和材料清单。工单有一个 Nextcloud 内部目录链接时直接复用；
有多个目录时先回复选择第几个；没有链接时，确认后按原有部门、现场、工单目录规则创建并回写链接。
旧链接找不到目录时，预览会提示重新创建；确认后自动建目录并回写新链接，继续沿用原转存任务。
核对后发送 `@机器人 确认上传材料`；紧接材料预览也可回复 `@机器人 确定` 或 `@机器人 确认`。
程序确认入队后返回任务编号，全部材料（包括小文件）复用原有飞书下载、Nextcloud 转存与群内链接通知链路。
同名文件会改名保存，避免覆盖原材料。确认前可要求排除附件，或发送 `@机器人 取消上传材料`。
预览有效期 30 分钟；已提交的任务不能通过取消预览停止。

需启用 Agent、Nextcloud 和材料后台队列，并完成 Jira 用户映射。发起人须有工单编辑权限；
Jira 服务账号须能调用 `/rest/api/2/user/permission/search` 校验该权限。
已有链接须指向配置的 Nextcloud 内部材料目录（`/index.php/f/编号` 或 `/f/编号`），服务账号须可访问该目录。
原有创建事项时的附件大小分流不变；群历史分页与单任务最多 100 个材料源的既有限制仍然适用。

## 项目结构

```
jira-agent/
├── config.py                    # 配置管理
├── jira_client.py               # Jira API 封装
├── feishu_client.py             # 飞书 REST API 发送
├── user_mapper.py               # 用户映射
├── site_config.py               # 站点→群映射
├── report_config.py             # 报告配置管理
├── report_generator.py          # 报告生成器
├── card_templates.py            # 卡片模板
├── feishu_ws_producer.py        # WS 长连接生产者（仅接收事件入队列）
├── feishu_worker.py             # 事件消费者（从队列读取并处理）
├── message_queue.py             # Redis 消息队列工具
├── handlers.py                  # 消息/卡片回调事件处理器
├── health_server.py             # asyncio 健康检查 HTTP 服务
├── webhook_main.py              # Flask Webhook + 管理 API 入口
├── Dockerfile                   # 统一镜像（command 区分服务）
├── helm/jira-agent/             # Helm Chart（推荐使用）
│   ├── Chart.yaml
│   ├── values.yaml
│   └── templates/
├── docs/
│   ├── jira_webhook_setup.md
│   └── feishu_app_setup.md
├── requirements.txt
└── .env.example
```

## 快速开始

### 1. 配置飞书应用

参考 [docs/feishu_app_setup.md](docs/feishu_app_setup.md) 创建飞书应用并获取凭证。

### 2. 配置 Jira Webhook

参考 [docs/jira_webhook_setup.md](docs/jira_webhook_setup.md) 在 Jira 中配置 Webhook。

### 3. 使用 Helm 部署（推荐）

```bash
# 构建统一镜像
docker build -t jira-agent:latest .

# 部署 Helm Chart
helm upgrade --install jira-agent helm/jira-agent \
  --namespace jira-agent --create-namespace \
  --set image.repository=jira-agent \
  --set image.tag=latest \
  --set feishu.appId="cli_xxxxxxxxxxxx" \
  --set feishu.appSecret="your_secret" \
  --set jira.url="https://jira.company.com" \
  --set jira.username="your_username" \
  --set jira.password="your_password" \
  --set jiraWebhook.adminApiKey="your_admin_key" \
  --set jiraWebhook.defaultNotifyChatId="oc_xxxxx"

# 检查状态
kubectl get pods -n jira-agent -w

# 查看部署说明
helm get notes jira-agent -n jira-agent
```

### 或使用 Helm + values 文件

```bash
# 复制并编辑 values 文件
cp helm/jira-agent/values.yaml my-values.yaml
# ... 编辑 my-values.yaml 填入实际配置 ...

helm upgrade --install jira-agent helm/jira-agent \
  --namespace jira-agent --create-namespace \
  -f my-values.yaml
```

> 所有 K8s 资源定义都在 Helm Chart 模板中，
> 查看 `k8s/helm/jira-agent/templates/` 了解具体实现。

### 4. 配置站点映射

```bash
# 添加站点
curl -X POST http://jira-webhook:8080/admin/sites \
  -H "X-API-Key: your_api_key" \
  -H "Content-Type: application/json" \
  -d '{
    "id": "beijing",
    "name": "北京现场",
    "jira_field_value": "北京",
    "feishu_chat_ids": ["oc_beijing_group_chat_id"],
    "jira_project_keys": "BJ,PROJ"
  }'
```

### 5. 配置每日报告

```bash
curl -X POST http://jira-webhook:8080/admin/reports \
  -H "X-API-Key: your_api_key" \
  -H "Content-Type: application/json" \
  -d '{
    "id": "bj-daily",
    "name": "北京每日汇总",
    "jql": "project = BJ AND updated >= -1d ORDER BY updated DESC",
    "schedule": "0 9 * * 1-5",
    "site_id": "beijing",
    "recipients": {"chats": ["oc_beijing_group_chat_id"], "users": []}
  }'
```

## 升级保障

- **feishu-bot**：单副本滚动更新（`maxSurge: 0`），preStop 优雅断开 WS → 新 Pod 连接 → 飞书回填消息
- **jira-webhook**：多副本滚动更新，Jira 自动重试失败请求
- **Redis AOF 持久化**：站点映射、报告配置和去重状态不丢失

## 环境变量

| 变量 | 说明 | 必填 |
|---|---|---|
| `FEISHU_APP_ID` | 飞书应用 App ID | ✅ |
| `FEISHU_APP_SECRET` | 飞书应用 App Secret | ✅ |
| `JIRA_URL` | Jira 服务器地址 | ✅ |
| `JIRA_USERNAME` | Jira 用户名 | ⚠️ |
| `JIRA_PASSWORD` | Jira 密码 | ⚠️ |
| `JIRA_TOKEN` | Jira Token（优先于用户名密码） | ⚠️ |
| `ADMIN_API_KEY` | 管理 API 鉴权密钥 | ✅ |
| `REDIS_URL` | Redis 连接地址 | ❌ |
| `DEFAULT_NOTIFY_CHAT_ID` | 默认通知飞书群 ID | ❌ |

完整列表见 `.env.example`。

## 运行测试

安装项目和测试依赖后运行全量单测：

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

Windows 若提示系统临时目录 `pytest-of-用户名` 拒绝访问，在项目目录的 PowerShell 中改用项目下的测试临时目录：

```powershell
New-Item -ItemType Directory -Force .pytest_cache\tmp | Out-Null
$env:PYTEST_DEBUG_TEMPROOT = (Resolve-Path .pytest_cache\tmp).Path
.\.venv\Scripts\python.exe -m pytest -q
```

GitLab CI 在原有分支推送和标签触发条件下，先运行 `unit-test`，全部通过后才运行 `container-image`。
流水线测试页可查看 JUnit 报告；测试失败会阻止镜像构建和推送。

Agent 每条消息默认最多处理 8 轮模型与工具交互；普通建单和 PRD 建单取得真实成功结果后直接返回回执。
现有部署若显式设置了 `AGENT_MAX_ITERATIONS=5`，需将部署配置或 Helm 的 `agent.maxIterations` 改为 `8`，并更新 `feishu-worker` Pod 才会使用新值。
达到上限的日志会记录本轮工具名称，便于区分正常步骤较多和重复调用；用户回复说明实际进度和失败原因。
同一轮中相同工具、相同参数已失败时停止重复提交；修改参数后可以继续处理。此记录不跨用户消息保留。
普通回复若暴露已识别的工具名、推演或步骤上限提示，复用中文回复整理一次，整理时禁用工具；失败时返回状态提示。

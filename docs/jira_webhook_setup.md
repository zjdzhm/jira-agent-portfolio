# Jira Webhook 配置指南

将此文档提供给 Jira 管理员，协助配置 Webhook。

## 配置步骤

### 1. 登录 Jira 管理后台

- Jira Server/Data Center: **设置 ⚙ → 系统 → Webhooks**
- Jira Cloud: **设置 ⚙ → 产品 → Webhooks**

### 2. 创建新的 Webhook

点击 **"创建 Webhook"** 按钮。

### 3. 填写以下信息

| 字段 | 值 |
|---|---|
| **名称** | `Jira Agent Webhook` |
| **URL** | `http://jira-webhook:8080/webhook/jira`（K8s 内部地址） |
| | 或 `https://jira-agent.sailyond.com/webhook/jira`（Ingress 域名） |

### 4. 选择触发事件

勾选以下事件：

- ✅ **Issue Created** — 事项创建
- ✅ **Issue Updated** — 事项更新
- ✅ **Comment Created** — 评论创建

接收这些事件不代表都会发送绑定群通知。绑定群只在事项状态实际变更为 **完成** 或 **拒绝** 时收到卡片，且仍受状态通知开关控制。
创建、评论、普通字段修改及其他状态变化不发送绑定群通知；已处于完成或拒绝状态的事项再次编辑也不通知。没有绑定群时直接跳过，不发送到默认通知群。
创建和评论事件继续保留，用于经办人私信、评论提及及信息待确认协调。

### 5. 可选：配置 Secret

如果配置了 `JIRA_WEBHOOK_SECRET`，在此填入相同的值以验证请求来源。

### 6. 保存

点击 **"保存"** 完成配置。

## 验证配置

1. 确认测试事项对应的站点已绑定飞书群，且状态通知开关已启用
2. 在 Jira 中创建一个新事项
3. 查看 jira-webhook 日志，确认收到 POST 请求，但绑定群不会收到创建通知：
   ```
   Jira webhook received: event=jira:issue_created issue=PROJ-123
   ```
4. 修改标题、描述、经办人或新增评论，确认绑定群没有变更通知
5. 将事项从其他状态流转到 **完成** 或 **拒绝**，确认只有对应站点的绑定群收到状态变更卡片
6. 在完成或拒绝状态下继续修改普通字段，确认不会再次发送绑定群通知

代码更新后，需要更新实际消费 Jira 事件的 `jira-worker`；只更新 `feishu-worker` 不会使 Jira 通知规则生效。

## 注意事项

- Webhook URL 必须从 Jira 服务器可达
- 如果使用 K8s 内部 DNS，确保 jira-webhook Service 名称正确
- 返回 200 表示成功，Jira 不会重试；其他状态码会触发 Jira 重试

# Jira Feishu Plugin — 创建 Issue 接口设计

## 概述

在现有 Plugin（`/rest/jirafeishu/1.0/`）上新增 `POST /create` 端点，以指定用户身份创建 Jira Issue。

**调用方**：飞书 Bot（`jira-agent`）的 Agent 模块，经多轮对话收集字段后调用。

**参考现有端点**：`POST /comment`、`POST /transition`、`POST /view` — 请求格式和错误处理保持一致。

---

## 端点

```
POST {jira_base_url}/rest/jirafeishu/1.0/create
```

**Header：**
```
Content-Type: application/json
X-Feishu-Bot-Key: {plugin_api_key}
```

**超时**：30s（与现有端点一致）

---

## Request

### 字段说明

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `userName` | string | **是** | 以该用户的身份创建 Issue，创建人和报告人均为该用户 |
| `projectKey` | string | **是** | 项目 Key，如 `"SMTAOITS"` |
| `summary` | string | **是** | Issue 标题 |
| `issuetypeName` | string | **是** | 问题类型名称，如 `"故障报告"`、`"外部需求"` |
| `description` | string | 否 | Issue 描述（纯文本） |
| `priorityName` | string | 否 | 优先级名称，如 `"P1 - 重大故障/高优"`。不传则使用项目默认优先级 |
| `extraFields` | object | 否 | 自定义字段键值对，key 为 fieldId（如 `"customfield_10403"`），value 格式见下方 |

### `extraFields` 值类型约定

| Jira 字段类型 | value 格式 | 示例 |
|-------------|-----------|------|
| `string` | 字符串直接传 | `"这是一段文本"` |
| `option`（单选下拉） | 选项值字符串 | `"SI-1020D"` |
| `option-with-child`（级联选择） | `"父级值 / 子级值"` 格式 | `"广东省深圳市 / R日上光电"` |
| `date` / `datetime` | `"YYYY-MM-DD"` 格式 | `"2026-09-01"` |
| `array`（多选） | 逗号+空格分隔 | `"3D成像, SPC"` |
| `user` | 用户名（Jira user key） | `"guojunhong"` |
| `priority` | 优先级名称 | `"P1 - 重大故障/高优"` （建议用 `priorityName` 顶层字段代替） |

**注意**：`issuetype`、`project` 已通过顶层字段指定，不要放入 `extraFields`。

影响版本在 Jira 创建元数据中使用字段名 `versions`。Bot 接受该字段名和版本名称，
在调用本插件前将字段名转换为 `affectedVersions`，复用插件现有的项目内版本名称到 ID 解析。
例如 Bot 工具的 `{"versions": "v1.6.1"}` 转为插件请求中的 `{"affectedVersions": "v1.6.1"}`。
修复版本继续使用 `fixVersions` 和版本名称。用户无需提供版本 ID；两个影响版本字段名同时出现且值不一致时，Bot 在发起创建前报错。

Bot 建单预览前使用 `resolve_assignee` 查询真实 Jira 人员，支持姓名、账号和邮箱；近似匹配只返回候选，不能直接指派。实际提交前再次检查明确指定的经办人是否为有效、可指派账号。经办人校验失败不提交、不占用提交保护，保留对话中的其他草稿内容。

模块应传入 Bot 工具的 `extra_fields.components`。兼容旧对话顶层 `components`，统一转入该字段；两处值冲突时先返回错误，不静默覆盖。

### 创建失败与恢复

Bot 依据下方已定义的前置拒绝错误码区分“明确未创建”与“结果未知”。明确拒绝允许修正重试，即使接口错误地使用了 HTTP 500。通用 `CREATE_FAILED`、超时和非结构化错误仍须核对，不能仅凭错误文本含“必填”解除保护：插件的工作流校验可能发生在实际 create 调用内。

待核对期间仍可查询经办人、修改和预览草稿。取消草稿会停止未完成提醒，但不会清掉上次请求的提交保护，也不会撤回请求。

管理员核对后恢复（在具有线上 Redis 配置的 **feishu-worker 容器**内执行；新版镜像才包含该命令）：

```sh
# 默认只查看，记录 review_token、项目、标题和提交时间，用于核对 Jira 和请求日志。
python -m src.agent.reconcile_creation --open-id ou_用户标识 --chat-id oc_会话标识

# 仅在管理员已确认该次请求未创建任何工单后执行，替换全部占位值。
python -m src.agent.reconcile_creation --open-id ou_用户标识 --chat-id oc_会话标识 --confirmed-not-created --expected-token 上一步的review_token --reason "核对Jira及请求日志确认本次未创建"
```

恢复入口不暴露给模型，不会重新创建工单；它只解除核对过的那次提交保护，保留草稿和附件引用。读取后记录若发生变化，恢复失败，需要重新核对。只查不到搜索结果不足以证明未创建，不能据此自动解锁。若已创建，直接使用实际工单编号继续处理，不按“未创建”恢复。旧版留下的待核对记录也可用该入口处理。

### 示例

#### 最小请求（只有必填字段）

```json
{
  "userName": "guojunhong",
  "projectKey": "SMTAOITS",
  "summary": "AOI 检测图像异常",
  "issuetypeName": "故障报告"
}
```

#### 完整请求（含所有可选字段）

```json
{
  "userName": "guojunhong",
  "projectKey": "SMTAOITS",
  "summary": "AOI 检测图像出现横纹",
  "issuetypeName": "故障报告",
  "description": "1.4.8 版本在武汉兆芯产线检测时，图像出现周期性横纹，影响判定准确率。",
  "priorityName": "P1 - 重大故障/高优",
  "extraFields": {
    "customfield_10403": "SI-1020D",
    "customfield_10703": "湖北省武汉市 / Z兆芯"
  }
}
```

#### 外部需求（含日期字段）

```json
{
  "userName": "guojunhong",
  "projectKey": "SMTAOITS",
  "summary": "客户要求支持自定义 ODA 颜色",
  "issuetypeName": "外部需求",
  "description": "客户产线要求不同工位使用不同颜色的 ODA 框以便区分。",
  "priorityName": "P2 - 严重故障/中优",
  "extraFields": {
    "customfield_10xxx": "产品A",
    "customfield_10703": "广东省深圳市 / R日上光电",
    "duedate": "2026-09-15"
  }
}
```

---

## Response

### 成功

HTTP 200，响应体遵循现有 `ApiResponse` 封装格式：

```json
{
  "success": true,
  "data": {
    "key": "SMTAOITS-6000",
    "id": "12345",
    "self": "https://jira.sailyond.com/rest/api/2/issue/12345"
  }
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `key` | string | Issue Key，如 `"SMTAOITS-6000"` |
| `id` | string | Issue 数字 ID |
| `self` | string | Issue REST API URL |

### 失败

HTTP 200，`success: false`：

```json
{
  "success": false,
  "error": {
    "code": "ERROR_CODE",
    "message": "人类可读的错误描述"
  }
}
```

#### 错误码

| 错误码 | HTTP Status | 说明 | 触发场景 |
|--------|-----------|------|---------|
| `PROJECT_NOT_FOUND` | 400 | 项目不存在 | `projectKey` 在 Jira 中不存在 |
| `ISSUETYPE_NOT_FOUND` | 400 | 问题类型不存在 | `issuetypeName` 在该项目中不存在 |
| `USER_NOT_FOUND` | 400 | 用户不存在 | `userName` 在 Jira 中不存在或已禁用 |
| `REQUIRED_FIELD_MISSING` | 400 | 必填字段缺失 | Jira 返回必填字段校验失败（如缺少必填的自定义字段） |
| `INVALID_FIELD_VALUE` | 400 | 字段值不合法 | 选项值不在允许范围内、日期格式错误、级联字段子值不匹配等 |
| `PERMISSION_DENIED` | 403 | 用户无权在该项目创建 | `userName` 对 `projectKey` 没有创建权限 |
| `CREATE_FAILED` | 500 | 创建失败 | Jira 内部错误或其他未知异常 |
| `INVALID_REQUEST` | 400 | 请求参数缺失 | 缺少 `userName` / `projectKey` / `summary` / `issuetypeName` 等顶层必填字段 |

#### 错误响应示例

```json
{
  "success": false,
  "error": {
    "code": "REQUIRED_FIELD_MISSING",
    "message": "必填字段缺失: 设备型号 (customfield_10403), 测试现场 (customfield_10703)"
  }
}
```

```json
{
  "success": false,
  "error": {
    "code": "INVALID_FIELD_VALUE",
    "message": "字段 设备型号 (customfield_10403) 的值 '不存在的型号' 不在可选范围内"
  }
}
```

```json
{
  "success": false,
  "error": {
    "code": "PERMISSION_DENIED",
    "message": "用户 guojunhong 没有在项目 SMTAOITS 中创建 Issue 的权限"
  }
}
```

---

## 实现要点

### 1. 用户身份
- 使用 `userName` 调用 Jira 的 `IssueManager.create()`（或等效 API），确保创建人 = 报告人 = `userName`
- 先通过 `UserManager` 验证 `userName` 存在且活跃

### 2. 字段处理流程

```
1. 校验顶层必填字段（userName, projectKey, summary, issuetypeName）
2. 验证项目存在 → 获取 Project 对象
3. 验证用户存在 + 有创建权限
4. 验证 issuetypeName 在该项目中存在 → 获取 IssueType 对象
5. 构建 IssueInputParameters:
   a. 设置标准字段: summary, description, priority, issuetype, project
   b. 遍历 extraFields:
      - 获取 CustomField 对象（by fieldId）
      - 根据字段类型解析 value:
        · string → 直接设置
        · option → 从 options 中按名称匹配 → 设置 option 对象
        · option-with-child → 按 " / " 分割 → 分别匹配父级和子级 → 设置级联对象
        · date → 解析 YYYY-MM-DD → 设置 Date 对象
        · array → 按 ", " 分割 → 逐个匹配 → 设置数组
6. 调用 IssueManager.create(user, issueInputParameters)
7. 返回 key/id/self
```

### 3. option-with-child（级联字段）处理

输入格式：`"父级值 / 子级值"`（斜杠两侧各一个空格）

处理步骤：
1. 按 `" / "` 分割，得到 `[parentValue, childValue]`
2. 在 CustomField 的 options 中查找 `value == parentValue` 的 option
3. 在该 option 的 `children` 中查找 `value == childValue` 的 child
4. 构造 `{value: parentValue, child: {value: childValue}}`

如果父级值或子级值匹配不到对应的 option，返回 `INVALID_FIELD_VALUE`。

**备注**：此格式由调用方（Bot Agent）在 metadata 查询阶段展平生成，确保唯一性。

### 4. 安全性
- 所有请求必须携带有效的 `X-Feishu-Bot-Key`
- `userName` 必须是真实存在的 Jira 用户，**禁止**以不存在的用户身份创建
- 创建权限校验：调用 `PermissionManager.hasPermission(User, Permissions.CREATE_ISSUE, Project)`

### 5. 错误日志
- 创建成功后记录日志：`[userName] created [issueKey] in project [projectKey]`
- 校验失败记录日志：`Create issue validation failed for [userName]: [reason]`
- 内部异常记录完整堆栈，返回 `CREATE_FAILED` 给调用方（不泄露内部细节）

---

## 版本兼容

- `extraFields` 为可选字段，旧版 Bot（第一阶段）不传此字段，插件仍能处理标准字段的创建
- 未来如需新增字段类型支持，只需扩展 `extraFields` 的值格式约定，无需改动接口签名

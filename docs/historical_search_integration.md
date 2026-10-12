# === HISTORICAL_SEARCH_INTEGRATION: BEGIN ADDED DOCUMENT ===
# 历史 Jira 检索接入

该接入只替换明确的历史 Jira 只读检索，不修改实时 Jira 详情、我的事项、评论、
状态流转、创建事项、附件和材料转存逻辑。

## 启用条件

只有同时配置以下两项时，`feishu-worker` 才启动历史检索调度器：

```dotenv
HISTORICAL_SEARCH_URL=http://jira-agent-historical-search:8765
HISTORICAL_SEARCH_API_KEY=<与 jira_agent_revised 相同的密钥>
HISTORICAL_SEARCH_CSV_THRESHOLD=20
```

任意一项为空时，历史检索完全关闭，所有消息继续走原 Jira Agent。

## 路由边界

- 首次明确的历史缺陷检索提交给 `jira_agent_revised`。
- 已有完成结果时，由现有 LLM 根据短期对话判断继续筛选、重新查全库或回到原 Agent。
- 创建、修改、评论、流转、上传、我的事项、具体 Jira Key、JQL 和实时状态继续走原逻辑。
- 检索服务失败时不会自动改用实时 Jira 查询，避免两种检索语义混用。
- `/clear` 同时清除原会话和历史检索结果指针。

## 结果

`jira_agent_revised` 的分析文本直接发送到飞书，不由外层 Agent 二次改写。
结果数达到阈值时，再上传由检索服务生成的 CSV。

## 现有 K8s：复用线上模型

`helm/jira-agent/values-historical-existing-model.yaml` 已按 2026-10-09 核对的线上配置填写。
三个模型角色统一使用 `deepseek-v4.1-flash`，密钥复用现有 `LLM_API_KEY`。
模型基础地址为 `https://llm-api.sailyond.com/v1`，不要在 `modelBaseUrl` 后加 `/chat/completions`。

容器内路径已由 Dockerfile 和 Chart 配置，不需要写 Windows 本机路径：

| 内容 | 容器路径 | 来源 |
| --- | --- | --- |
| Jira 数据快照 | `/app/data/jira_issues_cleaned.json` | 构建镜像时复制 |
| 结果、记忆、索引等运行数据 | `/app/runtime` | 10Gi PVC，存储类 `csi-rbd-sc` |

语言模型和向量模型都调用 `https://llm-api.sailyond.com/v1`。向量模型使用
`Qwen/Qwen3-Embedding-0.6B` 的 `/v1/embeddings` 接口，复用 `LLM_API_KEY`，镜像不再包含本地模型权重。
当前数据快照不会自动从 Jira 更新；
更新源 JSON 后需重新构建检索镜像。PVC 保存 runtime，不会自动更新源 JSON。

PVC 保持 10Gi。独立检索 API 默认在每周日 03:00（`Asia/Shanghai`）全量清空
`/app/runtime/knowledge/threads`。Helm 对应 `historicalSearch.knowledgeReset`，星期编号按
Monday=0、Sunday=6。该检查由独立后台线程完成，不进入用户提交或推理链路。

如果计划时间仍有排队/运行中的任务、异步记忆写入，或一小时内刚完成且可能仍在发送的结果，
本次清理会推迟，并每 10 分钟重试。清空通过原子切换 `threads` 目录完成；向量索引、embedding
缓存、SQLite 任务记录、数据快照和 PVC 都会保留。部署必须保持单副本，以免多个实例同时
操作同一份本地 SQLite 和知识目录。

已清理的历史结果不能继续筛选，需要重新描述完整条件发起检索；飞书中的旧结果和已发送 CSV
不受影响。服务会识别清理后遗留的 Redis 会话引用、删除旧指针并给出重新检索提示。
该策略只由独立检索 API 启动，运行 Web UI/CLI 不会启动此定时清理。

### PowerShell 部署（使用桌面 kubeconfig）

先启动 Docker Desktop，并安装 Helm 3.14 或更新版本：

```powershell
winget install --id Helm.Helm -e
```

安装后重新打开 PowerShell，在仓库根目录运行：

```powershell
Set-Location D:\code\jira-agent
powershell -NoProfile -ExecutionPolicy Bypass -File .\helm\deploy-historical-search.ps1 -BuildImages
```

此命令会实际构建、推送镜像并升级线上 `jira-agent`。默认使用桌面的 `config.zhangbozhe`，
发布两个镜像，创建检索 Deployment、Service 和 10Gi PVC，最后重启 worker。
Docker 登录若提示凭据，填写镜像仓库账号。任一步骤失败都会停止，不继续部署未构建成功的镜像。

脚本自动读取现有模型和 Nextcloud 密钥，复用已有检索密钥；尚未配置时生成新检索密钥。
凭据通过标准输入交给 Helm，不保存密钥文件、不放入命令参数。其他配置从
`helm/jira-agent/values-historical-existing-model.yaml` 读取。

如果上述两个仓库已经有相同标签的镜像，可以跳过构建：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\helm\deploy-historical-search.ps1 -ImageTag '替换为已发布的镜像标签'
```

现有 Helm release 尚无 `historicalSearch` 配置，脚本使用 `--reset-then-reuse-values` 补齐新 Chart 默认值。
首次模型加载和建索引在后台执行，不设完成时间限制。期间 `/health` 正常响应、`/ready` 返回 503，
索引完成后才对外接收查询。初始化实际失败时健康检查返回失败并记录日志。
脚本持续等待新检索服务就绪，不使用 Helm 的限时等待；Ctrl+C 只停止脚本等待，不会终止线上建索引。
检查日志：

```powershell
$env:KUBECONFIG = "$env:USERPROFILE\Desktop\config.zhangbozhe"
kubectl -n jira-agent get pods,pvc,svc
kubectl -n jira-agent logs deployment/jira-agent-historical-search --tail=100
kubectl -n jira-agent logs deployment/jira-agent-feishu-worker --tail=100
```

部署成功后，在飞书发送“搜一下虚焊未检出的工单”，应收到任务编号和分析文本；
结果达到 20 条时，还会收到 `jira-<search_id>.csv`。
“搜索 Jira／我的 Jira”卡片仍使用实时 Jira 查询，不会因为本配置自动产生 CSV。

## 代码标记

所有新增接入代码均位于以下注释之间：

```text
HISTORICAL_SEARCH_INTEGRATION: BEGIN ...
HISTORICAL_SEARCH_INTEGRATION: END ...
```

原 Agent 的 `prepare_history()`、工具循环、建单保护和材料处理保持不变。
# === HISTORICAL_SEARCH_INTEGRATION: END ADDED DOCUMENT ===

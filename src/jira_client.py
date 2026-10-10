"""
Jira API 封装模块
基于 atlassian_python_api 库，提供统一的 Jira 操作接口。
通过 Jira Feishu Plugin 以用户权限执行操作。
"""

import json
import logging
import re
from typing import Any, Optional
from urllib.parse import quote

from atlassian import Jira

from src.config import BotConfig
from src.plugin_client import PluginJiraClient

logger = logging.getLogger(__name__)

_CREATE_METADATA_MAX_PAGES = 100
_MY_ISSUE_FIELDS = "summary,status,priority,assignee,updated"


def _my_issue_assignee_filter(user_name: str, project_keys: str) -> str:
    if not isinstance(user_name, str) or not user_name.strip() or len(user_name) > 255:
        raise JiraClientError("无法识别当前用户的 Jira 账号")
    if any(ord(char) < 32 for char in user_name):
        raise JiraClientError("Jira 用户名包含无效字符")
    query = f"assignee = {json.dumps(user_name, ensure_ascii=False)}"
    if not isinstance(project_keys, str):
        raise JiraClientError("群绑定的项目配置格式无效")
    if project_keys.strip() not in ("", "*"):
        projects = [key.strip().upper() for key in project_keys.split(",")]
        if any(not re.fullmatch(r"[A-Z][A-Z0-9_]*", key) for key in projects):
            raise JiraClientError("群绑定的项目 Key 格式无效")
        query += f" AND project IN ({','.join(projects)})"
    return query


def _my_issue_priority_filters(priorities: list[dict]) -> list[str]:
    """合并两套优先级后逐级查询，避免最近更新的低优事项挤掉高优事项。"""
    legacy = {name: rank for rank, name in enumerate(("highest", "high", "medium", "low", "lowest"))}
    groups = {}
    for priority in priorities:
        priority_id, name = str(priority["id"]), str(priority["name"]).strip().lower()
        if not priority_id.isdigit():
            raise JiraClientError("Jira 优先级 ID 格式无效")
        match = re.match(r"^p([0-4])(?:\s|[-—]|$)", name)
        rank = int(match[1]) if match else legacy.get(name)
        if rank is not None:
            groups.setdefault(rank, []).append(priority_id)
    filters = [f"priority IN ({','.join(groups[rank])})" for rank in sorted(groups)]
    known = [priority_id for ids in groups.values() for priority_id in ids]
    filters.append(f"(priority NOT IN ({','.join(known)}) OR priority IS EMPTY)" if known else "")
    return filters


class JiraClientError(Exception):
    """Jira 操作异常基类"""
    pass


class JiraAttachmentTooLarge(JiraClientError):
    """Jira 服务端明确拒绝过大的附件。"""


def _is_attachment_too_large_response(response) -> bool:
    """只把明确的 HTTP/响应文本识别为附件大小限制。"""
    status_code = int(getattr(response, "status_code", 0) or 0)
    if status_code == 413:
        return True
    if status_code < 400:
        return False
    body = str(getattr(response, "text", "") or "").lower()[:2000]
    markers = (
        "attachment is too large",
        "attachment too large",
        "maximum attachment size",
        "exceeds the maximum allowed size",
        "request entity too large",
        "payload too large",
        "附件过大",
        "附件大小超过",
        "超过附件上限",
    )
    return any(marker in body for marker in markers)


class JiraClient:
    """Jira API 客户端封装"""

    def __init__(self, config: BotConfig):
        self._config = config
        self._client: Optional[Jira] = None
        self._plugin: Optional[PluginJiraClient] = None
        self._connect()

    def _connect(self):
        """建立 Jira 连接"""
        # 初始化插件客户端（必须）
        self._plugin = PluginJiraClient(self._config)
        logger.info("Plugin client initialized")

        kwargs = {
            "url": self._config.jira_url,
            "verify_ssl": self._config.jira_verify_ssl,
            "timeout": 30,  # HTTP 请求超时 30 秒，防止阻塞事件循环
        }
        if self._config.jira_token:
            kwargs["token"] = self._config.jira_token
        else:
            kwargs["username"] = self._config.jira_username
            kwargs["password"] = self._config.jira_password

        logger.info(
            "Connecting to Jira at %s (auth: %s)",
            self._config.jira_url,
            "token" if self._config.jira_token else "basic",
        )
        try:
            self._client = Jira(**kwargs)
            # 验证连接
            myself = self._client.myself()
            logger.info("Jira connected as: %s", myself.get("displayName", "unknown"))
        except Exception as e:
            raise JiraClientError(f"Failed to connect to Jira: {e}") from e

    @property
    def client(self) -> Jira:
        if self._client is None:
            raise JiraClientError("Jira client not initialized")
        return self._client

    # ── 查询方法 ──

    def get_issue(self, key: str, fields: Optional[str] = None,
                  user_name: Optional[str] = None) -> dict:
        """获取事项详情（通过插件以用户权限获取）"""
        return self._plugin.get_issue(key, fields=fields, user_name=user_name)

    def get_issue_field_value(self, key: str, field_name: str) -> Any:
        """获取事项的指定字段值（含自定义字段）"""
        try:
            return self.client.issue_field_value(key, field_name)
        except Exception as e:
            raise JiraClientError(
                f"Failed to get field '{field_name}' for {key}: {e}"
            ) from e

    def get_issue_fields(self, key: str) -> dict:
        """获取事项的所有字段"""
        try:
            return self.client.issue_fields(key)
        except Exception as e:
            raise JiraClientError(
                f"Failed to get fields for {key}: {e}"
            ) from e

    def jql(
        self,
        query: str,
        fields: Optional[str] = None,
        limit: int = 50,
        start: int = 0,
        user_name: Optional[str] = None,
    ) -> dict:
        """执行 JQL 查询（通过插件以用户权限查询）"""
        return self._plugin.jql(
            query, fields=fields, limit=limit, start=start,
            user_name=user_name,
        )

    def _my_issue_queries(self, user_name: str, project_keys: str) -> dict[str, str]:
        base = _my_issue_assignee_filter(user_name, project_keys)
        statuses = self.client.get_all_statuses()
        if not isinstance(statuses, list):
            raise JiraClientError("未取得 Jira 状态列表，无法区分已解决和未解决事项")
        pending_ids = [str(status["id"]) for status in statuses
                       if str(status.get("name", "")).strip().lower()
                       in {"pending for field validation", "待现场验证"}]
        if any(not status_id.isdigit() for status_id in pending_ids):
            raise JiraClientError("Jira 待现场验证状态 ID 格式无效")
        unresolved, resolved = 'statusCategory != Done', 'statusCategory = Done'
        if pending_ids:
            ids = ','.join(pending_ids)
            unresolved = f"({unresolved} OR status IN ({ids}))"
            resolved = f"({resolved} AND status NOT IN ({ids}))"
        return {"unresolved": f"{base} AND {unresolved}",
                "resolved": f"{base} AND {resolved}", "all": base}

    def _my_issue_bucket(self, query: str, user_name: str, limit: int) -> list[dict]:
        issues = []
        while len(issues) < limit:
            result = self.jql(query + " ORDER BY updated DESC, key DESC",
                              fields=_MY_ISSUE_FIELDS, limit=limit - len(issues),
                              start=len(issues), user_name=user_name)
            batch = result.get("issues") or []
            if not batch:
                break
            issues.extend(batch[:limit - len(issues)])
            if len(issues) >= result["total"]:
                break
        return issues

    def _my_issues_by_priority(self, query: str, user_name: str, limit: int) -> list[dict]:
        priorities = self.client.get_all_priorities()
        if not isinstance(priorities, list) or not priorities:
            raise JiraClientError("未取得 Jira 优先级列表，无法按优先级排序")
        issues = []
        for priority_filter in _my_issue_priority_filters(priorities):
            remaining = limit - len(issues)
            if remaining <= 0:
                break
            bucket_query = f"{query} AND {priority_filter}" if priority_filter else query
            issues.extend(self._my_issue_bucket(bucket_query, user_name, remaining))
        return issues

    def get_my_issues(self, user_name: str, limit: int = 20,
                      project_keys: str = "", view: str = "unresolved", *,
                      assignee: Optional[str] = None, query_filter: str = "") -> dict:
        """按本人权限查询；待现场验证归入待跟进，跨项目统一 P0～P4 后取前 N 项。"""
        if view not in {"unresolved", "resolved", "all"}:
            raise JiraClientError("事项范围必须为 unresolved、resolved 或 all")
        if type(limit) is not int or limit < 1:
            raise JiraClientError("查询条数必须为正整数")
        # 经办人只是筛选条件；查询权限始终属于实际点击卡片的用户。
        queries = self._my_issue_queries(user_name if assignee is None else assignee, project_keys)
        if query_filter:
            queries = {name: f"{query} AND ({query_filter})" for name, query in queries.items()}
        query = queries[view]
        total = self.jql(query, fields="summary", limit=1, user_name=user_name)["total"]
        issues = self._my_issues_by_priority(query, user_name, min(limit, 50)) if total else []
        base_url = self._config.jira_url.rstrip("/")
        urls = {name: f"{base_url}/issues/?jql={quote(value + ' ORDER BY priority DESC, updated DESC', safe='')}"
                for name, value in queries.items()}
        return {"issues": issues, "total": total, "view": view, "jira_url": base_url,
                "jql_url": urls[view], "unresolved_url": urls["unresolved"],
                "resolved_url": urls["resolved"]}

    # ── 评论方法 ──

    def get_comments(self, issue_key: str) -> list[dict]:
        """获取事项的所有评论"""
        try:
            result = self.client.issue_get_comments(issue_key)
            return result.get("comments", [])
        except Exception as e:
            raise JiraClientError(
                f"Failed to get comments for {issue_key}: {e}"
            ) from e

    def add_comment(self, issue_key: str, body: str,
                    user_name: Optional[str] = None) -> dict:
        """添加评论（通过插件以用户权限添加）"""
        return self._plugin.add_comment(issue_key, body, user_name=user_name)

    # ── 用户方法 ──

    def find_user(self, query: str) -> list[dict]:
        """查找用户（按邮箱、用户名等）"""
        try:
            # Jira Server 用 username 参数，Jira Cloud 用 query 参数
            if self.client.cloud:
                return self.client.user_find_by_user_string(query=query)
            return self.client.user_find_by_user_string(username=query)
        except Exception as e:
            raise JiraClientError(
                f"Failed to find user '{query}': {e}"
            ) from e

    def is_assignable_user(self, project_key: str, username: str) -> bool:
        """提交前检查项目内可指派账号；最终写入权限仍由创建接口校验。"""
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", project_key):
            raise JiraClientError("项目编号无效")
        users = self.client.get(self.client.resource_url("user/assignable/search"), params={
            "project": project_key, "username": username, "maxResults": 1000,
        })
        if not isinstance(users, list):
            raise JiraClientError("可指派人员查询返回格式异常")
        return any(isinstance(user, dict) and user.get("active") is True
                   and str(user.get("name", "")).casefold() == username.casefold() for user in users)

    # ── 状态流转 ──

    def _get_resolution_options(self) -> tuple[list[dict], str]:
        try:
            return self.client.get_all_resolutions(), ""
        except Exception as exc:
            logger.warning("Failed to get resolution options: %s", exc)
            return [], f"解决结果选项查询失败，请稍后重试：{exc}"

    def get_transitions(self, issue_key: str,
                         user_name: Optional[str] = None,
                         transition_id: Optional[str] = None) -> list[dict]:
        """获取当前流转及解决结果选项，保留 Jira 的目标状态分类。"""
        try:
            data = self.client.get_issue_transitions_full(
                issue_key, transition_id=transition_id, expand="transitions.fields",
            )
            transitions = []
            resolution_lookup = None
            for transition in data.get("transitions", []):
                target = transition["to"]
                field = (transition.get("fields") or {}).get("resolution") or {}
                required = target["statusCategory"]["key"] == "done" or bool(field.get("required"))
                options, resolution_error = field.get("allowedValues"), ""
                if options is None and required:
                    resolution_lookup = resolution_lookup or self._get_resolution_options()
                    options, resolution_error = resolution_lookup
                transitions.append({
                    "id": transition["id"], "name": transition["name"], "to": target["name"],
                    "resolution_required": required,
                    "resolution_error": resolution_error,
                    "resolutions": [{"id": str(option["id"]), "name": option["name"]}
                                    for option in (options or [])],
                })
            return transitions
        except Exception as e:
            raise JiraClientError(
                f"Failed to get transitions for {issue_key}: {e}"
            ) from e

    def transition_issue(self, issue_key: str, transition_id,
                         user_name: Optional[str] = None,
                         resolution: Optional[str] = None) -> dict:
        """执行状态流转（通过插件以用户权限执行，按名称流转）"""
        # 插件需要流转名称，先查可用流转拿到名称
        transitions = self.get_transitions(
            issue_key, user_name=user_name, transition_id=str(transition_id),
        )
        matched = next((item for item in transitions
                        if str(item.get("id")) == str(transition_id)), None)
        if not matched:
            raise JiraClientError(
                f"Transition {transition_id} not found for {issue_key}"
            )
        if resolution is not None and not isinstance(resolution, str):
            raise JiraClientError("解决结果 resolution 必须是选项 ID 字符串")
        resolution = (resolution or "").strip()
        if matched["resolution_required"] and not resolution:
            raise JiraClientError("该流转必须提供解决结果 resolution，状态未变更，请选择解决结果后再提交")
        if resolution and matched["resolution_error"]:
            raise JiraClientError(matched["resolution_error"])
        if resolution and resolution not in {option["id"] for option in matched["resolutions"]}:
            raise JiraClientError("解决结果 resolution 无效，请从当前流转的解决结果选项中选择")
        return self._plugin.transition_issue(
            issue_key, matched["name"], user_name=user_name, resolution=resolution,
        )

    # ── 创建事项 ──

    def list_projects(self) -> list[dict]:
        """列出项目（SDK projects()）→ [{key, name}]"""
        try:
            projects = self.client.projects()
            return [
                {"key": p.get("key", ""), "name": p.get("name", "")}
                for p in projects
                if p.get("key")
            ]
        except Exception as e:
            raise JiraClientError(f"Failed to list projects: {e}") from e

    @staticmethod
    def _flatten_allowed_values(field: dict) -> list[str]:
        """把 allowedValues 展平为字符串列表。

        级联字段（option-with-child）展平为 "父级 / 子级" 格式，
        无子级的项直接用父级值；普通选项取 value（或 name）。
        """
        schema_type = (field.get("schema") or {}).get("type", "")
        values = field.get("allowedValues") or []
        if schema_type == "option-with-child":
            flat = []
            for parent in values:
                if isinstance(parent, dict):
                    pv = parent.get("value", "")
                    children = parent.get("children") or parent.get("child") or []
                    if children:
                        for child in children:
                            cv = child.get("value", "") if isinstance(child, dict) else str(child)
                            flat.append(f"{pv} / {cv}" if pv and cv else (pv or cv))
                    elif pv:
                        flat.append(pv)
                elif parent:
                    flat.append(str(parent))
            return flat
        flat = []
        for v in values:
            if isinstance(v, dict):
                sv = v.get("value") or v.get("name")
                if sv:
                    flat.append(str(sv))
            elif v:
                flat.append(str(v))
        return flat

    @staticmethod
    def _read_create_metadata_pages(fetch_page, **params) -> list[dict]:
        """读完 Jira 创建元数据分页；异常时不把部分结果当作完整列表。"""
        values = []
        start = 0
        for _ in range(_CREATE_METADATA_MAX_PAGES):
            page = fetch_page(**params)
            batch = page.get("values") if isinstance(page, dict) else None
            if not isinstance(batch, list) or any(not isinstance(item, dict) for item in batch):
                raise JiraClientError("创建元数据返回格式无效，未取得完整列表")
            if page.get("start", start) != start:
                raise JiraClientError("创建元数据分页位置异常，未取得完整列表")
            values.extend(batch)
            start += len(batch)
            total = page.get("total")
            if total is not None and (type(total) is not int or total < 0):
                raise JiraClientError("创建元数据分页总数无效，未取得完整列表")
            if page.get("last") is True or (total is not None and start >= total):
                return values
            if total is None and page.get("last") is not False:
                return values
            if not batch:
                raise JiraClientError("创建元数据分页为空但尚未结束，未取得完整列表")
            params["start"] = start
        raise JiraClientError("创建元数据分页超出上限，未取得完整列表")

    def _complete_component_options(self, project_key: str, issuetypes: list[dict]) -> None:
        """仅补查已在创建界面出现的模块字段，同一项目只查询一次。"""
        missing_options = [
            field for issue_type in issuetypes for field in issue_type["fields"]
            if field["id"] == "components" and not field.get("allowedValues")
        ]
        if not missing_options:
            return
        try:
            components = self.client.get_project_components(project_key)
            if not isinstance(components, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("name"), str)
                or not item["name"].strip() for item in components
            ):
                raise JiraClientError("项目模块列表返回格式无效")
            options = {"allowedValues": [item["name"] for item in components]}
        except Exception as exc:
            logger.warning("Get project components failed for %s: %s", project_key, exc)
            options = {"allowedValuesError": (
                "未获取到项目模块选项，请检查 Jira 连接和查询账号权限；"
                "不能据此判断模块不存在，也不能将必填模块留空。"
            )}
        for field in missing_options:
            field.update(options)

    def get_create_metadata(self, project_key: str) -> dict:
        """获取项目各问题类型全部可创建字段，保留必填标记、选项和默认值。

        返回:
            {
              "project_key": "SMTAOITS",
              "issuetypes": [
                {"id": "...", "name": "故障报告", "fields": [
                   {"id": "summary", "name": "概要", "required": true, "type": "string"},
                   {"id": "customfield_10403", "name": "设备型号", "required": true,
                    "type": "option", "allowedValues": ["SI-1020", ...]},
                   ...
                ]},
              ]
            }
        过滤掉 project / issuetype 两个由接口自动确定的字段。
        模块选项缺失时补查项目模块；补查失败在该字段返回 allowedValuesError。
        """
        try:
            types = self._read_create_metadata_pages(
                self.client.issue_createmeta_issuetypes, project=project_key,
            )
            issuetypes = []
            for t in types:
                type_id = t.get("id")
                if not type_id:
                    continue
                fields = self._read_create_metadata_pages(
                    self.client.issue_createmeta_fieldtypes,
                    project=project_key, issue_type_id=type_id,
                )
                field_list = []
                for f in fields:
                    fid = f.get("fieldId", "")
                    if fid in ("project", "issuetype"):
                        continue
                    schema = f.get("schema") or {}
                    entry = {
                        "id": fid,
                        "name": f.get("name", fid),
                        "required": bool(f.get("required", False)),
                        "type": schema.get("type", ""),
                    }
                    allowed = self._flatten_allowed_values(f)
                    if allowed:
                        entry["allowedValues"] = allowed
                    # 字段默认值：外部需求等类型的 description 预填模板
                    # （网页创建时描述框里的模板即此值，Jira wiki 格式）
                    if f.get("hasDefaultValue") and f.get("defaultValue") is not None:
                        entry["defaultValue"] = f.get("defaultValue")
                    field_list.append(entry)
                issuetypes.append({
                    "id": type_id,
                    "name": t.get("name", type_id),
                    "fields": field_list,
                })
            self._complete_component_options(project_key, issuetypes)
            return {"project_key": project_key, "issuetypes": issuetypes}
        except Exception as e:
            raise JiraClientError(
                f"Failed to get create metadata for {project_key}: {e}"
            ) from e

    def create_issue(self, user_name: str, project_key: str, summary: str,
                     issuetype_name: str, description: str = "",
                     priority_name: str = "", assignee: Optional[str] = None,
                     extra_fields: Optional[dict] = None) -> dict:
        """创建事项（通过插件以用户权限创建，返回 {key, id, ...}）

        :param assignee: 经办人 Jira 用户名；为空时不传（Plugin 不设置经办人）
        """
        return self._plugin.create_issue(
            user_name, project_key, summary, issuetype_name,
            description=description, priority_name=priority_name,
            assignee=assignee, extra_fields=extra_fields,
        )

    def update_issue_description(self, issue_key: str, description: str):
        """回写系统生成的材料链接，不改变其他 Jira 字段。"""
        try:
            return self.client.issue_update(
                issue_key, {"description": description},
            )
        except Exception as exc:
            raise JiraClientError(
                f"Update description for {issue_key} failed: {exc}"
            ) from exc

    def add_attachment(self, issue_key: str, filename: str, content: bytes) -> list[dict]:
        """上传附件到事项（REST /issue/{key}/attachments）

        Args:
            issue_key: 事项编号（如 SMTAOITS-123）
            filename: 附件文件名
            content: 二进制内容

        Returns:
            附件信息列表（filename / size 等）

        Raises:
            JiraClientError: 上传失败
        """
        return self._post_attachment(issue_key, filename, content)

    def add_attachment_file(
        self, issue_key: str, filename: str, local_path: str,
    ) -> list[dict]:
        """Upload a bounded temporary file without loading it into memory."""
        try:
            with open(local_path, "rb") as attachment:
                return self._post_attachment(issue_key, filename, attachment)
        except JiraClientError:
            raise
        except (OSError, ValueError) as exc:
            raise JiraClientError(
                f"Read attachment {filename} for {issue_key} failed: {exc}"
            ) from exc

    def _post_attachment(self, issue_key: str, filename: str, file_body) -> list[dict]:
        import requests

        headers = {"X-Atlassian-Token": "no-check"}
        auth = None
        if self._config.jira_token:
            headers["Authorization"] = f"Bearer {self._config.jira_token}"
        else:
            auth = (self._config.jira_username, self._config.jira_password)
        url = (
            f"{self._config.jira_url.rstrip('/')}"
            f"/rest/api/2/issue/{issue_key}/attachments"
        )
        try:
            response = requests.post(
                url, files={"file": (filename, file_body)}, headers=headers,
                auth=auth, verify=self._config.jira_verify_ssl,
                timeout=max(1, int(self._config.jira_attachment_timeout)),
            )
            if _is_attachment_too_large_response(response):
                raise JiraAttachmentTooLarge(
                    f"Jira 拒绝附件 {filename}：文件超过服务端大小限制"
                )
            response.raise_for_status()
            return response.json()
        except JiraAttachmentTooLarge:
            raise
        except Exception as exc:
            raise JiraClientError(
                f"Add attachment {filename} to {issue_key} failed: {exc}"
            ) from exc

    # ── 变更历史 ──

    def get_changelog(
        self, issue_key: str, start: int = 0, limit: int = 50
    ) -> dict:
        """获取事项变更历史"""
        try:
            return self.client.get_issue_changelog(issue_key, start, limit)
        except Exception as e:
            raise JiraClientError(
                f"Failed to get changelog for {issue_key}: {e}"
            ) from e

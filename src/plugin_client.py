"""
Jira Feishu Plugin 客户端封装
通过 Jira 插件 REST API 以用户权限执行操作。
插件路径: /rest/jirafeishu/1.0/
"""

import logging
from typing import Any, Optional

import httpx

from src.config import BotConfig

logger = logging.getLogger(__name__)

PLUGIN_BASE = "/rest/jirafeishu/1.0"
_CREATE_REJECTION_CODES = {
    "PROJECT_NOT_FOUND", "ISSUETYPE_NOT_FOUND", "USER_NOT_FOUND", "REQUIRED_FIELD_MISSING",
    "INVALID_FIELD_VALUE", "PERMISSION_DENIED", "INVALID_REQUEST",
}


def _is_create_rejection(response) -> bool:
    """仅信任创建接口文档列出的前置拒绝，HTTP 400 本身不能证明未创建。"""
    try:
        body = response.json()
    except ValueError:
        return False
    error = body.get("error") if isinstance(body, dict) else None
    return (isinstance(error, dict) and body.get("success") is False
            and error.get("code") in _CREATE_REJECTION_CODES)


class PluginJiraClientError(Exception):
    """插件客户端异常"""
    def __init__(self, message: str, *, outcome_unknown: bool = False):
        super().__init__(message)
        self.outcome_unknown = outcome_unknown


def _normalize_create_fields(extra_fields: dict) -> dict:
    """将 Jira 元数据字段名接到插件已有的版本名称解析入口。"""
    fields = extra_fields.copy()
    if "versions" not in fields:
        return fields
    if "affectedVersions" in fields and fields["affectedVersions"] != fields["versions"]:
        raise PluginJiraClientError("影响版本 versions 与 affectedVersions 的值不一致，请只保留一个选择")
    fields["affectedVersions"] = fields.pop("versions")
    return fields


class PluginJiraClient:
    """插件 API 客户端，以用户身份操作 Jira"""

    def __init__(self, config: BotConfig):
        self._config = config
        self._base_url = f"{config.jira_url}{PLUGIN_BASE}"
        self._headers = {
            "Content-Type": "application/json",
            "X-Feishu-Bot-Key": config.jira_plugin_api_key,
        }

    def _request(self, method: str, path: str,
                  json_data: Optional[dict] = None,
                  params: Optional[dict] = None) -> Any:
        """发起请求并解析 ApiResponse 包装"""
        url = f"{self._base_url}{path}"
        kwargs = {
            "headers": self._headers,
            "verify": self._config.jira_verify_ssl,
            "timeout": 30,
        }
        if method == "POST":
            kwargs["json"] = json_data or {}
        elif params:
            kwargs["params"] = params

        resp = httpx.request(method, url, **kwargs)
        if resp.status_code >= 400:
            raise PluginJiraClientError(
                f"Plugin API error ({resp.status_code}): {resp.text[:200]}",
                outcome_unknown=(not _is_create_rejection(resp) if path == "/create"
                                 else resp.status_code >= 500 or resp.status_code == 408),
            )

        body = resp.json()
        # ApiResponse 格式: {"success": true, "data": ...}
        if isinstance(body, dict) and "success" in body:
            if not body.get("success", False):
                err = body.get("error", {})
                code = err.get("code", "ERROR") if isinstance(err, dict) else "ERROR"
                msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                raise PluginJiraClientError(
                    f"Plugin API error [{code}]: {msg}",
                    outcome_unknown=path == "/create" and code not in _CREATE_REJECTION_CODES,
                )
            return body.get("data")
        # 非包装格式（如 health 端点）
        return body

    def _issue_info_to_atlassian(self, info: dict) -> dict:
        """将插件 IssueInfo 转为 atlassian 库格式"""
        fields = {
            "summary": info.get("summary", ""),
            "description": info.get("description", ""),
            "status": {"name": info.get("status", "未知")},
            "priority": {"name": info.get("priority", "")},
            "assignee": {"displayName": info.get("assignee", "")},
            "reporter": {"displayName": info.get("reporter", "")},
            "issuetype": {"name": info.get("issueType", "")},
            "created": info.get("created", ""),
            "updated": info.get("updated", ""),
            "project": {"key": info.get("projectKey", ""), "name": info.get("projectName", "")},
        }
        return {
            "key": info.get("key", ""),
            "id": info.get("key", ""),
            "self": f"{self._config.jira_url}/rest/api/2/issue/{info.get('key', '')}",
            "fields": fields,
        }

    # ── 可替换的 5 个方法 ──

    def get_issue(self, key: str, fields: Optional[str] = None,
                  user_name: Optional[str] = None) -> dict:
        """获取事项详情（POST /view）"""
        try:
            data = self._request("POST", "/view", {
                "userName": user_name,
                "issueKey": key,
            })
            return self._issue_info_to_atlassian(data)
        except PluginJiraClientError:
            raise
        except Exception as e:
            raise PluginJiraClientError(f"Failed to get issue {key}: {e}") from e

    def jql(
        self,
        query: str,
        fields: Optional[str] = None,
        limit: int = 50,
        start: int = 0,
        user_name: Optional[str] = None,
    ) -> dict:
        """执行 JQL 查询（POST /search）"""
        try:
            data = self._request("POST", "/search", {
                "userName": user_name,
                "jql": query,
                "maxResults": limit,
                "start": start,
            })
            issues = data.get("issues", [])
            return {
                "issues": [self._issue_info_to_atlassian(i) for i in issues],
                "total": data.get("total", len(issues)),
                "start": data.get("start", start),
                "maxResults": data.get("maxResults", limit),
            }
        except PluginJiraClientError:
            raise
        except Exception as e:
            raise PluginJiraClientError(f"JQL query failed: {e}") from e

    def add_comment(self, issue_key: str, body: str,
                    user_name: Optional[str] = None) -> dict:
        """添加评论（POST /comment）"""
        try:
            data = self._request("POST", "/comment", {
                "userName": user_name,
                "issueKey": issue_key,
                "text": body,
            })
            return data
        except PluginJiraClientError:
            raise
        except Exception as e:
            raise PluginJiraClientError(
                f"Failed to add comment to {issue_key}: {e}"
            ) from e

    def get_transitions(self, issue_key: str,
                        user_name: Optional[str] = None) -> list[dict]:
        """获取可用的状态流转（GET /transitions/{issueKey}）"""
        try:
            data = self._request("GET", f"/transitions/{issue_key}",
                                 params={"userName": user_name})
            if isinstance(data, list):
                return [
                    {
                        "id": t.get("id", ""),
                        "name": t.get("name", ""),
                        "to": t.get("toStatusName", ""),
                    }
                    for t in data
                ]
            return data.get("data", []) if isinstance(data, dict) else []
        except PluginJiraClientError:
            raise
        except Exception as e:
            raise PluginJiraClientError(
                f"Failed to get transitions for {issue_key}: {e}"
            ) from e

    def transition_issue(self, issue_key: str, transition_name: str,
                         user_name: Optional[str] = None,
                         resolution: Optional[str] = None) -> dict:
        """执行状态流转（POST /transition，按流转名称）"""
        payload = {
            "userName": user_name,
            "issueKey": issue_key,
            "transitionName": transition_name,
        }
        if resolution:
            payload["resolution"] = resolution
        try:
            self._request("POST", "/transition", payload)
            logger.info("Transitioned %s with name=%s", issue_key, transition_name)
            return {}
        except PluginJiraClientError:
            raise
        except Exception as e:
            raise PluginJiraClientError(
                f"Failed to transition {issue_key}: {e}"
            ) from e

    def create_issue(self, user_name: str, project_key: str, summary: str,
                     issuetype_name: str, description: str = "",
                     priority_name: str = "", assignee: Optional[str] = None,
                     extra_fields: Optional[dict] = None) -> dict:
        """创建事项（POST /create，以用户权限创建）

        :param assignee: 经办人 Jira 用户名；为空时不传（Plugin 不设置经办人）
        """
        payload = {
            "userName": user_name,
            "projectKey": project_key,
            "summary": summary,
            "issuetypeName": issuetype_name,
        }
        if description:
            payload["description"] = description
        if priority_name:
            payload["priorityName"] = priority_name
        if assignee:
            payload["assignee"] = assignee
        if extra_fields:
            payload["extraFields"] = _normalize_create_fields(extra_fields)
        try:
            data = self._request("POST", "/create", payload)
            logger.info(
                "%s created issue %s in project %s",
                user_name, data.get("key", ""), project_key,
            )
            return data
        except PluginJiraClientError:
            raise
        except Exception as e:
            raise PluginJiraClientError(
                f"Failed to create issue in {project_key}: {e}", outcome_unknown=True,
            ) from e

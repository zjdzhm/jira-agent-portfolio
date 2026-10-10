"""保留 lark-oapi 1.6.1 在卡片事件封装中遗漏的表单数据。"""

from hashlib import sha256

from lark_oapi.channel import FeishuChannel


class FormAwareFeishuChannel(FeishuChannel):
    async def _handle_interaction_event(self, data):
        event = getattr(data, "event", None)
        action = getattr(event, "action", None)
        form_value = getattr(action, "form_value", None)
        value = getattr(action, "value", None)
        if isinstance(value, dict) and value.get("type") in ("search_jira", "related_issues"):
            # SDK 按按钮 value 去重；表单内容及回调身份必须参与去重。
            action.value = {**value, "_form_value": form_value if isinstance(form_value, dict) else {}}
            event_id = getattr(getattr(data, "header", None), "event_id", None)
            submission_id = event_id or getattr(event, "token", None)
            if isinstance(submission_id, str) and submission_id:
                action.value["_submission_id"] = sha256(submission_id.encode()).hexdigest()
        await super()._handle_interaction_event(data)


def card_action_arguments(event) -> dict:
    """队列入口和单体入口使用同一份卡片回调参数。"""
    value = getattr(getattr(event, "action", None), "value", None)
    action_value = dict(value) if isinstance(value, dict) else {}
    form_value = action_value.pop("_form_value", {})
    action_value.pop("_submission_id", None)
    return {
        "action_value": action_value,
        "form_value": form_value if isinstance(form_value, dict) else {},
        "operator_open_id": getattr(getattr(event, "operator", None), "open_id", ""),
        "chat_id": getattr(event, "chat_id", ""),
        "message_id": getattr(event, "message_id", ""),
    }

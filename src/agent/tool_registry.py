"""
工具注册模块
装饰器式工具注册，自动从函数签名+docstring 推断 JSON Schema。
工具以 OpenAI function-calling 格式暴露给 LLM。
"""

import inspect
import json
import logging
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# 类型映射：python 类型注解 → JSON Schema 类型
_TYPE_MAP = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
}


def _to_schema_type(annotation) -> str:
    """将类型注解映射为 JSON Schema 类型"""
    if annotation in _TYPE_MAP:
        return _TYPE_MAP[annotation]
    # Optional[X] / X | None → 取 X
    origin = getattr(annotation, "__origin__", None)
    args = getattr(annotation, "__args__", None)
    if origin is not None and args:
        non_none = [a for a in args if a is not type(None)]
        if non_none:
            return _to_schema_type(non_none[0])
    return "string"  # 未知类型兜底


class ToolRegistry:
    """工具注册表：注册工具并生成 OpenAI function-calling 定义"""

    def __init__(self):
        self._tools: dict[str, dict] = {}
        self._functions: dict[str, Callable] = {}

    def register(
        self,
        name: str,
        description: str,
        parameters: Optional[dict] = None,
    ):
        """装饰器：注册一个异步工具函数

        Args:
            name: 工具名（LLM 调用时使用）
            description: 工具功能描述（LLM 选择工具的依据）
            parameters: 显式 JSON Schema；不提供则从签名+docstring 推断
        """
        def decorator(func):
            params = parameters or self._infer_schema(func)
            self._tools[name] = {
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": params,
                },
            }
            self._functions[name] = func
            return func
        return decorator

    def get_tool_definitions(self) -> list[dict]:
        """返回全部工具的 OpenAI function-calling 定义"""
        return list(self._tools.values())

    def has_tool(self, name: str) -> bool:
        return name in self._functions

    async def execute(self, name: str, arguments: dict, context: dict) -> dict:
        """执行工具

        Args:
            name: 工具名
            arguments: 工具参数 dict（LLM 传入的 JSON）
            context: 注入依赖（jira_client, user_name 等），传给函数的 **context

        Returns:
            {"result": ...} 成功 / {"error": "..."} 失败
        """
        func = self._functions.get(name)
        if func is None:
            return {"error": f"工具 {name} 不存在"}
        try:
            if not callable(getattr(func, "__call__", None)):
                return {"error": f"工具 {name} 不可调用"}
            result = await func(**(arguments or {}), **context)
            return {"result": result}
        except Exception as e:
            logger.error("Tool %s failed: %s", name, e, exc_info=True)
            return {"error": f"{name} 执行失败: {e}"}

    def _infer_schema(self, func) -> dict:
        """从函数签名+docstring 推断 JSON Schema

        - 无默认值的参数为 required
        - 参数描述从 docstring 的 ":param xxx: desc" 行提取
        """
        sig = inspect.signature(func)
        doc = inspect.getdoc(func) or ""
        param_docs: dict[str, str] = {}
        for line in doc.splitlines():
            line = line.strip()
            if line.startswith(":param "):
                # ":param name: 描述" → ("name", "描述")
                head, _, desc = line[1:].partition(":")
                pname = head.replace("param", "", 1).strip()
                if pname:
                    param_docs[pname] = desc.strip()

        properties = {}
        required = []
        for pname, param in sig.parameters.items():
            if pname in ("context", "kwargs"):
                continue
            schema = {"type": _to_schema_type(param.annotation)}
            desc = param_docs.get(pname)
            if desc:
                schema["description"] = desc
            if param.default is not inspect.Parameter.empty:
                schema["default"] = param.default
            else:
                required.append(pname)
            properties[pname] = schema

        return {
            "type": "object",
            "properties": properties,
            "required": required,
        }


# 模块级单例
registry = ToolRegistry()

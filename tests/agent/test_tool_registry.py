"""测试工具注册模块"""

import pytest

from src.agent.tool_registry import ToolRegistry


def make_registry():
    r = ToolRegistry()

    @r.register(
        name="add",
        description="两数相加",
        parameters={
            "type": "object",
            "properties": {
                "a": {"type": "integer"},
                "b": {"type": "integer"},
            },
            "required": ["a", "b"],
        },
    )
    async def add(a: int, b: int, **context):
        return {"sum": a + b}

    @r.register(name="greet", description="打招呼")
    async def greet(name: str = "world", **context):
        """打招呼

        :param name: 名字
        """
        return {"hello": name}

    return r


@pytest.mark.asyncio
class TestToolRegistry:
    def test_register_and_definitions(self):
        r = make_registry()
        defs = r.get_tool_definitions()
        names = [d["function"]["name"] for d in defs]
        assert names == ["add", "greet"]

        add_def = defs[0]
        assert add_def["type"] == "function"
        assert add_def["function"]["parameters"]["required"] == ["a", "b"]

    def test_schema_inference(self):
        """greet 未显式传 parameters，应从签名推断"""
        r = make_registry()
        defs = r.get_tool_definitions()
        greet_def = defs[1]
        params = greet_def["function"]["parameters"]
        # name 有默认值 → 不在 required，且带 default
        assert params["required"] == []
        assert params["properties"]["name"]["type"] == "string"
        assert params["properties"]["name"]["default"] == "world"
        # docstring 的 :param 描述被提取
        assert params["properties"]["name"]["description"] == "名字"
        # context 参数不应出现在 schema 中
        assert "context" not in params["properties"]

    def test_has_tool(self):
        r = make_registry()
        assert r.has_tool("add")
        assert not r.has_tool("nope")

    async def test_execute_success(self):
        r = make_registry()
        result = await r.execute("add", {"a": 1, "b": 2}, {})
        assert result == {"result": {"sum": 3}}

    async def test_execute_injects_context(self):
        r = make_registry()
        result = await r.execute("greet", {}, {"greeting_prefix": "hi"})
        assert result == {"result": {"hello": "world"}}

    async def test_execute_unknown_tool(self):
        r = make_registry()
        result = await r.execute("nope", {}, {})
        assert "error" in result

    async def test_execute_missing_args(self):
        """缺必填参数 → 工具抛 TypeError → 返回 error"""
        r = make_registry()
        result = await r.execute("add", {"a": 1}, {})
        assert "error" in result

    async def test_execute_invalid_json_args(self):
        """LLM 传入非 dict 参数 → 返回 error"""
        r = make_registry()
        result = await r.execute("add", "not-a-dict", {})
        assert "error" in result

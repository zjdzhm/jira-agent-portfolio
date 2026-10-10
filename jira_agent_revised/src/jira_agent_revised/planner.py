from __future__ import annotations
from datetime import datetime
from langchain_core.language_models.chat_models import BaseChatModel
from langsmith import traceable

from .config import Settings
from .prompts import QUERY_PLANNER_PROMPT
from .schemas import QueryPlan


class QueryPlanner:
    """Convert one natural-language search condition into a structured QueryPlan."""

    def __init__(self, settings: Settings, model: BaseChatModel) -> None:
        structured = model.with_structured_output(
            QueryPlan,
            method=settings.structured_output_method,
            extra_body={"enable_thinking": False},
        )
        self.chain = QUERY_PLANNER_PROMPT | structured

    @staticmethod
    def _coerce(value: object) -> QueryPlan | None:
        if isinstance(value, QueryPlan):
            return value
        if isinstance(value, dict):
            try:
                return QueryPlan.model_validate(value)
            except Exception:
                return None
        return None

    @traceable(name="jira.query_plan")
    def plan(self, user_query: str) -> QueryPlan:
        current_date = datetime.now().astimezone().date().isoformat()

        validation_feedback = ""
        last_error: Exception | None = None

        for attempt in range(2):
            try:
                plan = self.chain.invoke(
                    {
                        "user_query": user_query,
                        "current_date": current_date,
                        "validation_feedback": validation_feedback,
                    }
                )

                if plan is None:
                    raise ValueError(
                        "Query Planner returned empty structured output."
                    )

                if not isinstance(plan, QueryPlan):
                    plan = QueryPlan.model_validate(plan)

                plan.semantic_query = plan.semantic_query.strip()
                return plan

            except Exception as exc:
                last_error = exc

                validation_feedback = (
                    "上一次 QueryPlan 没有通过结构化校验，请重新生成完整 QueryPlan。\n"
                    "必须严格遵守以下要求：\n"
                    "1. 所有日期字段只能使用 YYYY-MM-DD。\n"
                    "2. 禁止使用 now-3M、now-7d、today、yesterday、"
                    "last_month、three months ago 等相对日期字符串。\n"
                    "3. 如果用户给出相对时间，请根据上面的当前日期转换为绝对日期。\n"
                    "4. 不要删除用户原始的故障语义条件。\n"
                    f"上一次校验错误：{exc}"
                )

        raise RuntimeError(
            "Query Planner 连续两次没有生成合法 QueryPlan。"
        ) from last_error

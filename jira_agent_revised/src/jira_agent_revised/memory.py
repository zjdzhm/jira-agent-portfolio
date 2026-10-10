from __future__ import annotations

import sqlite3

from langchain.agents.middleware import (
    ClearToolUsesEdit,
    ContextEditingMiddleware,
    SummarizationMiddleware,
)
from langchain_core.language_models.chat_models import BaseChatModel
from langgraph.checkpoint.sqlite import SqliteSaver

from .config import Settings
from .prompts import SHORT_TERM_SUMMARY_PROMPT


class MemoryBundle:
    """Thread-level short-term conversation memory persisted in SQLite."""

    def __init__(self, settings: Settings) -> None:
        self.connection = sqlite3.connect(
            str(settings.checkpoint_db_path),
            check_same_thread=False,
        )
        self.checkpointer = SqliteSaver(self.connection)

    def close(self) -> None:
        self.connection.close()


def build_context_middleware(
    settings: Settings,
    summary_model: BaseChatModel,
):
    """Build short-term context editing and summarization middleware."""
    return [
        ContextEditingMiddleware(
            edits=[
                ClearToolUsesEdit(
                    trigger=settings.clear_tool_results_trigger_tokens,
                    keep=settings.clear_tool_results_keep,
                    clear_tool_inputs=False,
                    placeholder="[较早的紧凑工具 receipt 已清理]",
                )
            ]
        ),
        SummarizationMiddleware(
            model=summary_model,
            trigger=("tokens", settings.summary_trigger_tokens),
            keep=("messages", settings.summary_keep_messages),
            summary_prompt=SHORT_TERM_SUMMARY_PROMPT,
        ),
    ]

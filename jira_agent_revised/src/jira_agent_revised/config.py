from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application configuration loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    jira_json_path: Path = Field(alias="JIRA_JSON_PATH")

    model_api_key: str = Field(
        validation_alias=AliasChoices("MODEL_API_KEY", "LLM_API_KEY"),
    )
    model_base_url: str = Field(
        default="https://llm-api.sailyond.com/v1",
        validation_alias=AliasChoices("MODEL_BASE_URL", "LLM_API_URL"),
    )
    model_name: str = Field(
        default="deepseek-v4.1-flash",
        validation_alias=AliasChoices("MODEL_NAME", "LLM_MODEL"),
    )
    judge_model_name: str | None = Field(
        default=None,
        alias="JUDGE_MODEL_NAME",
    )
    memory_model_name: str | None = Field(
        default=None,
        alias="MEMORY_MODEL_NAME",
    )
    structured_output_method: Literal[
        "function_calling",
        "json_schema",
        "json_mode",
    ] = Field(
        default="function_calling",
        alias="STRUCTURED_OUTPUT_METHOD",
    )
    model_timeout_seconds: float = Field(
        default=300.0,
        ge=1,
        alias="MODEL_TIMEOUT_SECONDS",
    )
    model_max_retries: int = Field(
        default=2,
        ge=0,
        alias="MODEL_MAX_RETRIES",
    )

    runtime_dir: Path = Field(
        default=Path("./runtime"),
        alias="RUNTIME_DIR",
    )

    embedding_model_name: str = Field(
        default="Qwen/Qwen3-Embedding-0.6B",
        alias="EMBEDDING_MODEL_NAME",
    )
    embedding_batch_size: int = Field(
        default=64,
        ge=1,
        alias="EMBEDDING_BATCH_SIZE",
    )
    embedding_max_chars: int = Field(
        default=2400,
        ge=256,
        alias="EMBEDDING_MAX_CHARS",
    )
    embedding_query_instruction: str = Field(
        default=(
            "Given a Jira issue search query, retrieve historical Jira issues "
            "that are relevant to the described problem or failure phenomenon."
        ),
        alias="EMBEDDING_QUERY_INSTRUCTION",
    )

    bm25_top_k: int = Field(default=1000, ge=1, alias="BM25_TOP_K")
    vector_top_k: int = Field(default=1000, ge=1, alias="VECTOR_TOP_K")
    bm25_score_threshold: float = Field(
        default=0.0,
        alias="BM25_SCORE_THRESHOLD",
    )
    vector_score_threshold: float = Field(
        default=0.0,
        ge=-1.0,
        le=1.0,
        alias="VECTOR_SCORE_THRESHOLD",
    )
    bm25_weight: float = Field(
        default=0.4,
        ge=0.0,
        alias="BM25_WEIGHT",
    )
    vector_weight: float = Field(
        default=0.6,
        ge=0.0,
        alias="VECTOR_WEIGHT",
    )
    rrf_k: int = Field(default=60, ge=1, alias="RRF_K")

    judge_relevant_score: int = Field(
        default=70,
        ge=0,
        le=100,
        alias="JUDGE_RELEVANT_SCORE",
    )
    judge_irrelevant_score: int = Field(
        default=30,
        ge=0,
        le=100,
        alias="JUDGE_IRRELEVANT_SCORE",
    )
    judge_batch_size: int = Field(
        default=24,
        ge=1,
        le=64,
        alias="JUDGE_BATCH_SIZE",
    )
    judge_max_concurrency: int = Field(
        default=4,
        ge=1,
        le=32,
        alias="JUDGE_MAX_CONCURRENCY",
    )
    judge_max_chars_per_issue: int = Field(
        default=2400,
        ge=500,
        alias="JUDGE_MAX_CHARS_PER_ISSUE",
    )

    boundary_window_size: int = Field(
        default=7,
        ge=3,
        le=31,
        alias="BOUNDARY_WINDOW_SIZE",
    )
    boundary_max_steps: int = Field(
        default=16,
        ge=1,
        le=32,
        alias="BOUNDARY_MAX_STEPS",
    )
    boundary_guard_min: int = Field(
        default=96,
        ge=0,
        alias="BOUNDARY_GUARD_MIN",
    )
    boundary_guard_ratio: float = Field(
        default=0.08,
        ge=0.0,
        le=1.0,
        alias="BOUNDARY_GUARD_RATIO",
    )
    boundary_small_corpus: int = Field(
        default=180,
        ge=1,
        alias="BOUNDARY_SMALL_CORPUS",
    )

    # 0 means no truncation of the current full Jira context.
    current_issue_max_chars: int = Field(
        default=0,
        ge=0,
        alias="CURRENT_ISSUE_MAX_CHARS",
    )
    supplemental_context_max_chars: int = Field(
        default=120000,
        ge=1000,
        alias="SUPPLEMENTAL_CONTEXT_MAX_CHARS",
    )

    recent_query_memories: int = Field(
        default=6,
        ge=0,
        le=50,
        alias="RECENT_QUERY_MEMORIES",
    )
    memory_answer_max_chars: int = Field(
        default=12000,
        ge=1000,
        alias="MEMORY_ANSWER_MAX_CHARS",
    )
    memory_manifest_max_items: int = Field(
        default=250,
        ge=1,
        alias="MEMORY_MANIFEST_MAX_ITEMS",
    )
    search_history_limit: int = Field(
        default=100,
        ge=1,
        le=1000,
        alias="SEARCH_HISTORY_LIMIT",
    )

    summary_trigger_tokens: int = Field(
        default=12000,
        ge=1000,
        alias="SUMMARY_TRIGGER_TOKENS",
    )
    summary_keep_messages: int = Field(
        default=12,
        ge=2,
        alias="SUMMARY_KEEP_MESSAGES",
    )
    clear_tool_results_trigger_tokens: int = Field(
        default=16000,
        ge=1000,
        alias="CLEAR_TOOL_RESULTS_TRIGGER_TOKENS",
    )
    clear_tool_results_keep: int = Field(
        default=3,
        ge=0,
        alias="CLEAR_TOOL_RESULTS_KEEP",
    )

    @model_validator(mode="after")
    def inherit_optional_model_names(self) -> Settings:
        if not self.judge_model_name:
            self.judge_model_name = self.model_name
        if not self.memory_model_name:
            self.memory_model_name = self.model_name
        return self

    @property
    def knowledge_dir(self) -> Path:
        return self.runtime_dir / "knowledge"

    @property
    def embedding_cache_dir(self) -> Path:
        return self.runtime_dir / "embedding_cache"

    @property
    def vector_index_dir(self) -> Path:
        return self.runtime_dir / "vector_index"

    @property
    def checkpoint_db_path(self) -> Path:
        return self.runtime_dir / "agent_checkpoints.sqlite"

    @property
    def openai_base_url(self) -> str:
        """Accept either an OpenAI base URL or one of its full endpoint URLs."""
        value = self.model_base_url.rstrip("/")
        for suffix in (
            "/chat/completions",
            "/embeddings",
            "/rerank",
            "/score",
        ):
            if value.endswith(suffix):
                return value[: -len(suffix)]
        return value

    def ensure_runtime_dirs(self) -> None:
        for path in (
            self.runtime_dir,
            self.knowledge_dir,
            self.embedding_cache_dir,
            self.vector_index_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)

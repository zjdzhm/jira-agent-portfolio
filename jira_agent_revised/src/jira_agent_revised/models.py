from __future__ import annotations

import hashlib
import math

from langchain_classic.embeddings import CacheBackedEmbeddings
from langchain_classic.storage import LocalFileStore
from langchain_core.embeddings import Embeddings
from langchain_openai import ChatOpenAI, OpenAIEmbeddings

from .config import Settings


def _chat_model(settings: Settings, model_name: str) -> ChatOpenAI:
    return ChatOpenAI(
        model=model_name,
        api_key=settings.model_api_key,
        base_url=settings.openai_base_url,
        temperature=0,
        timeout=settings.model_timeout_seconds,
        max_retries=settings.model_max_retries,
    )


def build_agent_model(settings: Settings) -> ChatOpenAI:
    return _chat_model(settings, settings.model_name)


def build_judge_model(settings: Settings) -> ChatOpenAI:
    return _chat_model(settings, settings.judge_model_name or settings.model_name)


def build_memory_model(settings: Settings) -> ChatOpenAI:
    return _chat_model(settings, settings.memory_model_name or settings.model_name)


class InstructedNormalizedEmbeddings(Embeddings):
    """Add the Qwen query instruction and keep cosine vectors normalized."""

    def __init__(self, client: Embeddings, query_instruction: str) -> None:
        self.client = client
        instruction = query_instruction.strip()
        self.query_prefix = f"Instruct: {instruction}\nQuery: " if instruction else ""

    @staticmethod
    def _normalize(vector: list[float]) -> list[float]:
        norm = math.sqrt(sum(value * value for value in vector))
        if norm == 0:
            return vector
        return [value / norm for value in vector]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [
            self._normalize(vector)
            for vector in self.client.embed_documents(texts)
        ]

    def embed_query(self, text: str) -> list[float]:
        return self._normalize(
            self.client.embed_query(f"{self.query_prefix}{text}")
        )


def _embedding_cache_namespace(settings: Settings) -> str:
    identity = "|".join(
        (
            "openai-compatible-v1",
            settings.openai_base_url,
            settings.embedding_model_name,
            settings.embedding_query_instruction.strip(),
        )
    )
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]
    return f"jira__remote__{digest}__"


def build_embeddings(settings: Settings) -> CacheBackedEmbeddings:
    client = OpenAIEmbeddings(
        model=settings.embedding_model_name,
        api_key=settings.model_api_key,
        base_url=settings.openai_base_url,
        chunk_size=settings.embedding_batch_size,
        check_embedding_ctx_length=False,
        request_timeout=settings.model_timeout_seconds,
        max_retries=settings.model_max_retries,
    )
    instruction = settings.embedding_query_instruction.strip()
    underlying = InstructedNormalizedEmbeddings(
        client,
        instruction,
    )

    store = LocalFileStore(settings.embedding_cache_dir)
    return CacheBackedEmbeddings.from_bytes_store(
        underlying,
        store,
        namespace=_embedding_cache_namespace(settings),
        batch_size=settings.embedding_batch_size,
        query_embedding_cache=True,
        key_encoder="sha256",
    )

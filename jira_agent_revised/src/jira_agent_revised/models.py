from __future__ import annotations

from langchain_classic.embeddings import CacheBackedEmbeddings
from langchain_classic.storage import LocalFileStore
from langchain_huggingface import HuggingFaceEmbeddings
from langchain_openai import ChatOpenAI

from .config import Settings


def _chat_model(settings: Settings, model_name: str) -> ChatOpenAI:
    return ChatOpenAI(
        model=model_name,
        api_key=settings.model_api_key,
        base_url=settings.model_base_url,
        temperature=0,
        timeout=settings.model_timeout_seconds,
        max_retries=settings.model_max_retries,
    )


def build_agent_model(settings: Settings) -> ChatOpenAI:
    return _chat_model(settings, settings.model_name)


def build_judge_model(settings: Settings) -> ChatOpenAI:
    return _chat_model(settings, settings.judge_model_name)


def build_memory_model(settings: Settings) -> ChatOpenAI:
    return _chat_model(settings, settings.memory_model_name)


def build_embeddings(settings: Settings) -> CacheBackedEmbeddings:
    model_path = str(settings.embedding_model_path.expanduser().resolve())
    instruction = settings.embedding_query_instruction.strip()
    query_prompt = f"Instruct: {instruction}\nQuery: " if instruction else ""

    underlying = HuggingFaceEmbeddings(
        model_name=model_path,
        model_kwargs={"device": settings.embedding_device},
        encode_kwargs={
            "batch_size": settings.embedding_batch_size,
            "normalize_embeddings": True,
        },
        query_encode_kwargs={
            "prompt": query_prompt,
            "normalize_embeddings": True,
        },
        show_progress=settings.embedding_show_progress,
    )

    store = LocalFileStore(settings.embedding_cache_dir)
    return CacheBackedEmbeddings.from_bytes_store(
        underlying,
        store,
        namespace=f"jira__{settings.embedding_model_path.name}__",
        batch_size=settings.embedding_batch_size,
        query_embedding_cache=True,
        key_encoder="sha256",
    )

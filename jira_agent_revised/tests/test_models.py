import math
from types import SimpleNamespace

from langchain_core.embeddings import Embeddings

from jira_agent_revised.models import (
    InstructedNormalizedEmbeddings,
    _embedding_cache_namespace,
)


class RecordingRemoteEmbeddings(Embeddings):
    def __init__(self) -> None:
        self.documents: list[str] = []
        self.query = ""

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.documents.extend(texts)
        return [[3.0, 4.0] for _ in texts]

    def embed_query(self, text: str) -> list[float]:
        self.query = text
        return [3.0, 4.0]


def test_remote_embeddings_prefix_query_and_normalize_vectors() -> None:
    client = RecordingRemoteEmbeddings()
    embeddings = InstructedNormalizedEmbeddings(
        client,
        "Retrieve relevant Jira issues.",
    )

    document_vectors = embeddings.embed_documents(["J-1", "J-2"])
    query_vector = embeddings.embed_query("screen is blank")

    assert client.documents == ["J-1", "J-2"]
    assert client.query == (
        "Instruct: Retrieve relevant Jira issues.\nQuery: screen is blank"
    )
    assert document_vectors == [[0.6, 0.8], [0.6, 0.8]]
    assert query_vector == [0.6, 0.8]
    assert math.isclose(
        math.sqrt(sum(value * value for value in query_vector)),
        1.0,
    )


def test_embedding_cache_namespace_changes_with_remote_model_identity() -> None:
    settings = SimpleNamespace(
        openai_base_url="https://llm-api.example/v1",
        embedding_model_name="Qwen/Qwen3-Embedding-0.6B",
        embedding_query_instruction="Retrieve relevant Jira issues.",
    )
    original = _embedding_cache_namespace(settings)

    settings.embedding_model_name = "another-model"

    assert original.startswith("jira__remote__")
    assert _embedding_cache_namespace(settings) != original


def test_settings_normalize_full_openai_endpoint_url(tmp_path) -> None:
    from jira_agent_revised.config import Settings

    settings = Settings(
        JIRA_JSON_PATH=tmp_path / "jira.json",
        MODEL_API_KEY="test-key",
        MODEL_BASE_URL="https://llm-api.example/v1/chat/completions",
    )

    assert settings.openai_base_url == "https://llm-api.example/v1"


def test_settings_accept_parent_llm_environment_names(tmp_path) -> None:
    from jira_agent_revised.config import Settings

    settings = Settings(
        JIRA_JSON_PATH=tmp_path / "jira.json",
        LLM_API_KEY="test-key",
        LLM_API_URL="https://llm-api.example/v1/chat/completions",
        LLM_MODEL="deepseek-test",
    )

    assert settings.model_api_key == "test-key"
    assert settings.openai_base_url == "https://llm-api.example/v1"
    assert settings.model_name == "deepseek-test"
    assert settings.judge_model_name == "deepseek-test"
    assert settings.memory_model_name == "deepseek-test"

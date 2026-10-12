import json
from pathlib import Path
from types import SimpleNamespace

from langchain_core.embeddings import Embeddings

from jira_agent_revised.repository import JiraRepository
from jira_agent_revised.retrieval import HybridRetrievalService


class RecordingEmbeddings(Embeddings):
    def __init__(self) -> None:
        self.documents: list[str] = []

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.documents.extend(texts)
        return [[float(len(text)), 1.0] for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return [float(len(text)), 1.0]


def test_dense_index_bounds_model_input_without_mutating_repository(tmp_path: Path):
    data_path = tmp_path / "jira.json"
    data_path.write_text(
        json.dumps(
            [
                {
                    "issueKey": "J-1",
                    "basicDetails": {"summary": "summary"},
                    "description": "x" * 200,
                    "comments": [],
                },
                {
                    "issueKey": "J-2",
                    "basicDetails": {"summary": "short"},
                    "description": "brief",
                    "comments": [],
                },
            ]
        ),
        encoding="utf-8",
    )
    repository = JiraRepository(data_path)
    original = [document.page_content for document in repository.documents]
    settings = SimpleNamespace(
        vector_index_dir=tmp_path / "index",
        openai_base_url="https://llm-api.example/v1",
        embedding_model_name="Qwen/Qwen3-Embedding-0.6B",
        embedding_query_instruction="Retrieve relevant Jira issues.",
        embedding_max_chars=32,
    )
    embeddings = RecordingEmbeddings()

    service = HybridRetrievalService(settings, repository, embeddings)

    assert max(map(len, embeddings.documents)) <= 32
    assert repository.documents[0].page_content == original[0]
    assert len(repository.documents[0].page_content) > 32
    _, meta_path = service._index_paths()
    metadata = json.loads(meta_path.read_text(encoding="utf-8"))
    assert metadata["embeddingMaxChars"] == 32
    assert metadata["truncatedDocuments"] == 1

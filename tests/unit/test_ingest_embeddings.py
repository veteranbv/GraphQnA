import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from graphqna.embeddings import EmbeddingDimensionError
from graphqna.models.document import Document, DocumentChunk, DocumentMetadata

PATH = Path(__file__).resolve().parents[2] / "graphqna/ingest/embedder.py"


class FakeEmbeddings:
    """Returns vectors of the length given as the model name."""

    def __init__(self, model, api_key):
        self.length = int(model)

    def embed_query(self, text):
        return [0.1] * self.length

    def embed_documents(self, texts):
        return [self.embed_query(text) for text in texts]


class FakeDb:
    def __init__(self):
        self.writes, self.calls = 0, []

    def execute_write(self, query, params):
        self.writes += 1
        self.calls.append((" ".join(query.split()), params))
        return {"document_id": "d", "chunk_id": f"c{self.writes}"}


@pytest.fixture
def make_embedder(monkeypatch):
    """Load embedder.py without the Neo4j and OpenAI packages."""
    embeddings = ModuleType("neo4j_graphrag.embeddings")
    embeddings.OpenAIEmbeddings = FakeEmbeddings
    db = ModuleType("graphqna.db")
    db.Neo4jDatabase = db.VectorIndex = object
    monkeypatch.setitem(sys.modules, "neo4j_graphrag", ModuleType("neo4j_graphrag"))
    monkeypatch.setitem(sys.modules, "neo4j_graphrag.embeddings", embeddings)
    monkeypatch.setitem(sys.modules, "graphqna.db", db)
    spec = importlib.util.spec_from_file_location("graphqna_embedder", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def make(model_length, index_length, upsert=lambda node_id, vector: True):
        settings = SimpleNamespace(
            llm=SimpleNamespace(embedding_model=str(model_length), api_key=""),
            vector=SimpleNamespace(dimensions=index_length),
            graph=SimpleNamespace(
                chunk_label="Chunk",
                document_label="Document",
                next_chunk_rel="NEXT_CHUNK",
                part_of_document_rel="PART_OF_DOCUMENT",
            ),
        )
        index = SimpleNamespace(
            ensure_index_exists=lambda: True, upsert_node_embedding=upsert
        )
        return module.ChunkEmbedder(db=FakeDb(), vector_index=index, settings=settings)

    return make


def _document(chunks=2):
    return Document(
        text="text",
        metadata=DocumentMetadata(source="a.md"),
        chunks=[
            DocumentChunk(text=f"chunk {i}", index=i, start_char=0, end_char=7)
            for i in range(chunks)
        ],
    )


def test_a_vector_of_the_wrong_length_stops_the_ingest(make_embedder):
    embedder = make_embedder(model_length=3, index_length=4)
    with pytest.raises(EmbeddingDimensionError, match="EMBEDDING_DIMENSIONS is 4"):
        asyncio.run(embedder.embed_document_async(_document()))
    with pytest.raises(EmbeddingDimensionError):
        embedder.embed_document(_document())


def test_a_document_with_every_embedding_stored_is_a_success(make_embedder):
    stored = []
    embedder = make_embedder(4, 4, upsert=lambda node_id, vector: stored.append(node_id) or True)
    document = asyncio.run(embedder.embed_document_async(_document()))
    result = embedder.store_document_embeddings(document)
    assert result["status"] == "success"
    assert result["chunks_with_embeddings"] == 2
    assert [chunk.metadata["element_id"] for chunk in document.chunks] == stored


def test_a_chunk_without_its_embedding_is_reported(make_embedder):
    results = iter([True, False])
    embedder = make_embedder(4, 4, upsert=lambda node_id, vector: next(results))
    document = asyncio.run(embedder.embed_document_async(_document()))
    result = embedder.store_document_embeddings(document)
    assert result["status"] == "error"
    assert "Only 1 of 2 chunks" in result["message"]


def test_the_version_is_stored_with_the_document(make_embedder):
    embedder = make_embedder(4, 4)
    document = asyncio.run(embedder.embed_document_async(_document()))
    embedder.store_document_embeddings(document, "v3")
    (create, params), *chunks = embedder.db.calls
    assert create.startswith("CREATE (d:Document {") and "version: $version }" in create
    assert params["version"] == "v3"
    # A chunk without its document would be found by every search
    start = "MATCH (d:Document) WHERE elementId(d) = $document_id CREATE"
    assert len(chunks) == 2 and all(query.startswith(start) for query, _ in chunks)

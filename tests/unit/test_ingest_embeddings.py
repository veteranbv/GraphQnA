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
        self.writes, self.calls, self.stored = 0, [], False

    def execute_write(self, query, params):
        self.writes += 1
        self.calls.append((" ".join(query.split()), params))
        return {"document_id": "d", "chunk_id": f"c{self.writes}"}

    def execute_read(self, query, params):
        self.calls.append((" ".join(query.split()), params))
        return [{"stored": self.stored}]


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
            chunking=SimpleNamespace(chunk_size=1000, chunk_overlap=200),
            graph=SimpleNamespace(
                chunk_label="Chunk",
                document_label="Document",
                next_chunk_rel="NEXT_CHUNK",
                part_of_document_rel="PART_OF_DOCUMENT",
                from_chunk_rel="FROM_CHUNK",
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


def test_older_versions_are_the_other_documents_of_the_source(make_embedder):
    embedder = make_embedder(4, 4)
    embedder.db.execute_read = lambda query, params: embedder.db.calls.append((" ".join(query.split()), params)) or [{"ids": ["4:x:1"]}]
    assert embedder.older_versions(_document(), "4:x:7") == ["4:x:1"]
    [(query, params)] = embedder.db.calls
    assert query == (
        "MATCH (old:Document {source: $source}) WHERE elementId(old) <> $document_id "
        "RETURN collect(elementId(old)) AS ids"
    )
    assert params == {"source": "a.md", "document_id": "4:x:7"}


def test_an_entity_goes_with_the_last_chunk_that_mentions_it(make_embedder):
    embedder = make_embedder(4, 4)
    embedder.delete_documents(["4:x:1"])
    [(query, params)] = embedder.db.calls
    assert params == {"document_ids": ["4:x:1"]}
    assert query.startswith("MATCH (old:Document) WHERE elementId(old) IN $document_ids ")
    assert "(chunk)-[:PART_OF_DOCUMENT]->(old)" in query and "(entity)-[:FROM_CHUNK]->(chunk)" in query
    assert "FOREACH (node IN outdated | DETACH DELETE node)" in query
    assert query.endswith("WITH entity WHERE NOT EXISTS { (entity)-[:FROM_CHUNK]->() } DETACH DELETE entity")


@pytest.mark.parametrize("stored", [True, False])
def test_a_document_is_stored_when_there_is_only_this_version(make_embedder, stored):
    embedder = make_embedder(4, 4)
    embedder.db.stored = stored
    assert embedder.is_stored(_document()) is stored
    [(query, params)] = embedder.db.calls
    assert query == (
        "MATCH (d:Document {source: $source}) RETURN count(d) = 1 AND collect(properties(d).checksum) = [$checksum] AS stored"
    )
    assert params == {"source": "a.md", "checksum": params["checksum"]}
    embedder.finish_document(_document(), "4:x:7")
    assert embedder.db.calls[1] == (
        "MATCH (d) WHERE elementId(d) = $document_id SET d.checksum = $checksum",
        {"document_id": "4:x:7", "checksum": params["checksum"]},
    )


def test_the_text_and_the_settings_make_the_version(make_embedder):
    """After a change of the embedding model the stored vectors are of no use."""

    def checksum(text="text", model=4, **chunking):
        embedder = make_embedder(model, 4)
        vars(embedder.settings.chunking).update(chunking)
        document = _document()
        document.text = text
        embedder.is_stored(document)
        return embedder.db.calls[0][1]["checksum"]

    assert checksum() == checksum()
    others = [
        checksum("text."),
        checksum("text\ud800"),
        checksum(model=5),
        checksum(chunk_size=999),
        checksum(chunk_overlap=199),
    ]
    assert len({checksum(), *others}) == 6

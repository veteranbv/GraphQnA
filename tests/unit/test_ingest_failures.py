import asyncio
import importlib.util
import inspect
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

INGEST = Path(__file__).resolve().parents[2] / "graphqna/ingest"


class Neo4jWriter:
    """Like the one of neo4j-graphrag: an error from Neo4j is only a status."""

    result = SimpleNamespace(status="SUCCESS", metadata=None)

    def __init__(self, driver, neo4j_database=None):
        self.driver, self.neo4j_database = driver, neo4j_database

    async def run(self, graph, lexical_graph_config="default"):
        return self.result


class SimpleKGPipeline:
    """Runs only the writer."""

    def __init__(self, **kwargs):
        self.writer = kwargs["kg_writer"]

    async def run_async(self, text):
        await self.writer.run(graph=text)


class ChatOpenAI:
    """Gives no answer for a text with the word "kaolin"."""

    def __init__(self, model, **kwargs):
        self.model = model

    def with_structured_output(self, schema):
        def invoke(messages):
            if "kaolin" in messages[1]:
                raise RuntimeError("model not found")
            return schema(nodes=[], relationships=[])

        return SimpleNamespace(invoke=invoke)


@pytest.fixture
def ingest(monkeypatch):
    """The modules of the ingestion, without the Neo4j and OpenAI libraries."""
    stubs = {
        "langchain_openai": {"ChatOpenAI": ChatOpenAI},
        "langchain_core": {},
        "langchain_core.messages": {
            "SystemMessage": lambda content: content,
            "HumanMessage": lambda content: content,
        },
        "neo4j_graphrag": {},
        "neo4j_graphrag.components": {},
        "neo4j_graphrag.components.kg_writer": {"Neo4jWriter": Neo4jWriter},
        "neo4j_graphrag.experimental": {},
        "neo4j_graphrag.experimental.pipeline": {},
        "neo4j_graphrag.experimental.pipeline.kg_builder": {"SimpleKGPipeline": SimpleKGPipeline},
        "neo4j_graphrag.llm": {"OpenAILLM": object},
        "graphqna.db": {"Neo4jDatabase": object, "VectorIndex": object},
        "graphqna.ingest": {},
        "graphqna.ingest.chunker": {"DocumentChunker": object},
        "graphqna.ingest.embedder": {"ChunkEmbedder": object},
        "graphqna.ingest.kg_importer": {"KnowledgeGraphImporter": object},
    }
    for name, content in stubs.items():
        module = ModuleType(name)
        module.__dict__.update(content)
        monkeypatch.setitem(sys.modules, name, module)
    modules = SimpleNamespace()
    for name in ("kg_builder", "kg_writer", "pipeline"):
        spec = importlib.util.spec_from_file_location(
            f"graphqna.ingest.{name}", INGEST / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        setattr(modules, name, module)
    return modules


SETTINGS = SimpleNamespace(
    llm=SimpleNamespace(api_key="unused", model="model-from-settings"),
    neo4j=SimpleNamespace(database="kiln"),
    graph=SimpleNamespace(
        chunk_label="Chunk",
        document_label="Document",
        part_of_document_rel="PART_OF_DOCUMENT",
        next_chunk_rel="NEXT_CHUNK",
        from_chunk_rel="FROM_CHUNK",
    ),
    vector=SimpleNamespace(embedding_property="embedding"),
    entity_definitions=[],
    relation_definitions=[],
    schema_triplets=[],
    domain_name="Kiln",
    domain_prompts={},
)


def _build(ingest, chunks, advanced_kg=True):
    pipeline = object.__new__(ingest.pipeline.IngestionPipeline)
    pipeline.settings = SETTINGS
    pipeline.db = SimpleNamespace(get_driver=lambda: "driver")
    pipeline.llm = None
    pipeline.embedder = SimpleNamespace(embedder=None)
    pipeline.detected_schema = ingest.kg_builder.Schema(labels=[], relationshipTypes=[])
    pipeline.kg_builder = ingest.kg_builder.KnowledgeGraphBuilder(settings=SETTINGS)
    document = SimpleNamespace(
        text=" ".join(chunks),
        metadata=SimpleNamespace(mime_type="text/markdown"),
        chunks=[SimpleNamespace(id=str(i), text=text) for i, text in enumerate(chunks)],
    )
    return asyncio.run(pipeline._build_knowledge_graph(document, advanced_kg))


def test_chunks_without_a_graph_are_counted(ingest):
    result = _build(ingest, ["stoneware", "kaolin", "porcelain"])
    assert (result["status"], result["failed_chunks"], result["chunks"]) == ("success", 1, 3)


@pytest.mark.parametrize("chunks", [["kaolin"], ["kaolin", "more kaolin"]])
def test_a_document_without_any_graph_is_an_error(ingest, chunks):
    result = _build(ingest, chunks)
    assert result["status"] == "error"
    assert "model not found" in result["message"]


def test_a_document_without_chunks_is_no_error(ingest):
    assert _build(ingest, [])["status"] == "success"


@pytest.mark.parametrize("advanced_kg", [True, False])
def test_a_graph_that_neo4j_refuses_is_an_error(ingest, monkeypatch, advanced_kg):
    assert _build(ingest, ["stoneware"], advanced_kg)["status"] == "success"
    refused = SimpleNamespace(status="FAILURE", metadata={"error": "no procedure apoc.x"})
    monkeypatch.setattr(Neo4jWriter, "result", refused)
    result = _build(ingest, ["stoneware"], advanced_kg)
    assert result["status"] == "error"
    assert "no procedure apoc.x" in result["message"]


def test_the_library_still_sees_the_inputs_of_the_writer(ingest):
    writer = ingest.kg_writer.CheckedNeo4jWriter
    assert inspect.signature(writer.run) == inspect.signature(Neo4jWriter.run)


def test_the_builder_uses_the_model_from_the_settings(ingest):
    builder = ingest.kg_builder.KnowledgeGraphBuilder
    assert builder(settings=SETTINGS).llm.model == "model-from-settings"
    assert builder(settings=SETTINGS, model="other").llm.model == "other"


@pytest.mark.parametrize("name, cleared", [("a.md", ["cleared"]), ("a.pdf", []), ("missing.md", [])])
def test_the_database_is_cleared_only_for_a_file_that_can_be_read(ingest, tmp_path, name, cleared):
    (tmp_path / "a.md").write_text("stoneware")
    (tmp_path / "a.pdf").write_text("stoneware")
    events = []
    pipeline = object.__new__(ingest.pipeline.IngestionPipeline)
    pipeline.db = SimpleNamespace(clear_database=lambda: events.append("cleared"))

    async def process(document, advanced_kg):
        events.append(document.text)
        return {"status": "success"}

    pipeline._process_document = process
    result = asyncio.run(pipeline.ingest_document(tmp_path / name, clear_database=True))
    assert events == cleared + ["stoneware"] * len(cleared)
    assert result["status"] == ("success" if cleared else "error")
    events.clear()
    asyncio.run(pipeline.ingest_document(tmp_path / name))
    assert "cleared" not in events

import asyncio
import importlib.util
import inspect
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

INGEST = Path(__file__).resolve().parents[2] / "graphqna/ingest"


class Neo4jError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Driver:
    """Writes down the Cypher that it gets, and answers with the given errors first."""

    def __init__(self, *errors):
        self.queries, self.errors = [], list(errors)

    def execute_query(self, query_, database_=None, **parameters):
        self.queries.append((" ".join(query_.split()), database_, parameters))
        if self.errors:
            raise Neo4jError(self.errors.pop(0))


class Neo4jWriter:
    """Like the one of neo4j-graphrag: an error from Neo4j is only a status."""

    result = SimpleNamespace(status="SUCCESS", metadata=None)

    def __init__(self, driver, neo4j_database=None):
        self.driver, self.neo4j_database = driver, neo4j_database

    async def run(self, graph, lexical_graph_config="default"):
        return self.result


class SimpleKGPipeline:
    """Runs only the splitter, the embedder and the writer."""

    def __init__(self, **kwargs):
        self.options = kwargs
        self.runs.append(self)

    async def run_async(self, text):
        self.chunks = (await self.options["text_splitter"].run(text)).chunks
        self.vectors = [self.options["embedder"].embed_query(chunk.text) for chunk in self.chunks]
        await self.options["kg_writer"].run(graph=text)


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
    monkeypatch.setattr(SimpleKGPipeline, "runs", [], raising=False)
    stubs = {
        "langchain_openai": {"ChatOpenAI": ChatOpenAI},
        "langchain_core": {},
        "langchain_core.messages": {
            "SystemMessage": lambda content: content,
            "HumanMessage": lambda content: content,
        },
        "neo4j": {},
        "neo4j.exceptions": {"Neo4jError": Neo4jError},
        "neo4j_graphrag": {},
        "neo4j_graphrag.components": {},
        "neo4j_graphrag.components.kg_writer": {"Neo4jWriter": Neo4jWriter},
        "neo4j_graphrag.components.text_splitters": {},
        "neo4j_graphrag.components.text_splitters.base": {"TextSplitter": object},
        "neo4j_graphrag.components.types": {"TextChunk": SimpleNamespace, "TextChunks": SimpleNamespace},
        "neo4j_graphrag.embeddings": {},
        "neo4j_graphrag.embeddings.base": {"Embedder": object},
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


def _pipeline(ingest, driver):
    pipeline = object.__new__(ingest.pipeline.IngestionPipeline)
    pipeline.settings = SETTINGS
    pipeline.db = SimpleNamespace(get_driver=lambda: driver)
    pipeline.llm = None
    pipeline.embedder = SimpleNamespace(embedder=None, older_versions=lambda document, document_id: [])
    pipeline.detected_schema = ingest.kg_builder.Schema(labels=[], relationshipTypes=[])
    pipeline.kg_builder = ingest.kg_builder.KnowledgeGraphBuilder(settings=SETTINGS)
    return pipeline


def _build(ingest, chunks, advanced_kg=True, driver=None, pipeline=None):
    pipeline = pipeline or _pipeline(ingest, driver or Driver())
    document = SimpleNamespace(
        text=" ".join(chunks),
        metadata=SimpleNamespace(mime_type="text/markdown"),
        chunks=[
            SimpleNamespace(id=str(i), text=text, index=i, metadata={"element_id": f"4:x:{i}"})
            for i, text in enumerate(chunks)
        ],
    )
    return asyncio.run(pipeline._build_knowledge_graph(document, "4:x:7", advanced_kg))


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


@pytest.mark.parametrize("advanced_kg", [True, False])
def test_the_library_does_not_store_the_passages_again(ingest, advanced_kg):
    """It split the document itself, and every search found the same passages twice."""
    driver = Driver()
    _build(ingest, ["stoneware", "porcelain"], advanced_kg, driver)
    [run] = SimpleKGPipeline.runs
    given = [(chunk.text, chunk.index, chunk.metadata) for chunk in run.chunks]
    assert given == [
        ("stoneware", 0, {"stored_chunk": "4:x:0"}),
        ("porcelain", 1, {"stored_chunk": "4:x:1"}),
    ]
    assert all(run.vectors), "Neo4j refuses an empty vector"

    names = run.options["lexical_graph_config"]
    copies = {names["chunk_node_label"], names["document_node_label"]}
    assert len(copies) == 2 and copies.isdisjoint({"Chunk", "Document"}), "the index must not see the copies"
    assert all(label.startswith("__") for label in copies), "the kg methods hide only these labels from the model"
    assert names["node_to_chunk_relationship_type"] == "FROM_CHUNK"

    [(query, database, parameters)] = driver.queries
    assert (database, parameters) == ("kiln", {"stored_chunks": ["4:x:0", "4:x:1"]})
    assert f"MATCH (copy:{names['chunk_node_label']}) WHERE copy.stored_chunk IN $stored_chunks" in query
    assert f"(copy)-[:PART_OF_DOCUMENT]->(document:{names['document_node_label']})" in query
    assert "MERGE (entity)-[:FROM_CHUNK]->(chunk)" in query
    assert query.endswith("DETACH DELETE copy, document")


@pytest.mark.parametrize(
    "errors, tries, status",
    [
        (["Statement.EntityNotFound"], 2, "success"),
        (["Statement.EntityNotFound"] * 4, 5, "success"),
        (["Statement.EntityNotFound"] * 9, 5, "error"),
        (["Statement.SyntaxError"], 1, "error"),
    ],
)
def test_a_second_ingest_at_the_same_time_does_no_harm(ingest, monkeypatch, errors, tries, status):
    """The library merges equal entities in the whole database, also those of the other ingest."""
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(ingest.kg_writer.asyncio, "sleep", sleep)
    driver = Driver(*(f"Neo.ClientError.{error}" for error in errors))
    assert _build(ingest, ["stoneware"], driver=driver)["status"] == status
    assert len(driver.queries) == tries and driver.queries == driver.queries[:1] * tries
    assert len(waits) == tries - 1 and all(waits) and sum(waits) < 5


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


@pytest.mark.parametrize("stored", ["success", "error"])
@pytest.mark.parametrize("graph", ["success", "error"])
def test_only_a_document_with_its_graph_is_complete(ingest, stored, graph):
    steps = []

    async def embed(document):
        return document

    async def build(document, document_id, advanced_kg):
        steps.append(("graph", document_id))
        return {"status": graph}

    pipeline = object.__new__(ingest.pipeline.IngestionPipeline)
    pipeline.chunker = SimpleNamespace(chunk_document=lambda document: document)
    pipeline.embedder = SimpleNamespace(
        embed_document_async=embed,
        store_document_embeddings=lambda document: {"status": stored, "document_id": "4:x:7"},
        finish_document=lambda document, document_id: steps.append(("complete", document_id)),
    )
    pipeline._build_knowledge_graph = build
    pipeline.db = SimpleNamespace(get_database_stats=dict)
    pipeline.vector_index = SimpleNamespace(get_index_stats=dict)
    document = SimpleNamespace(chunks=[], metadata=SimpleNamespace(source="a.md"))
    result = asyncio.run(pipeline._process_document(document))
    if stored == graph == "success":
        assert (result["status"], steps) == ("success", [("graph", "4:x:7"), ("complete", "4:x:7")])
    else:
        assert (result["status"], steps) == ("error", [("graph", "4:x:7")] * (stored == "success"))


@pytest.mark.parametrize("advanced_kg", [True, False])
@pytest.mark.parametrize("older", [["4:x:1", "4:x:2"], []])
def test_the_old_version_goes_between_the_model_and_the_new_graph(ingest, monkeypatch, advanced_kg, older):
    """The model can fail, so it comes first. The library keeps old values of an entity, so the old one goes first."""
    steps = []
    pipeline = _pipeline(ingest, Driver())
    pipeline.embedder.older_versions = lambda document, document_id: steps.append(("find", document_id)) or older
    pipeline.embedder.delete_documents = lambda ids: steps.append(("delete", ids))
    pipeline.kg_importer = SimpleNamespace(
        forget_documents=lambda ids: steps.append(("forget", ids)),
        import_knowledge_graph=lambda kg, source, document_id: steps.append(("import", source, document_id)) or (2, 1),
    )

    def extract(text, schema):
        steps.append(("model", text))
        return SimpleNamespace(nodes=["n"] * (text != "empty"), relationships=[])

    async def write(self, graph, lexical_graph_config="default"):
        steps.append(("write",))
        return self.result

    pipeline.kg_builder.extract_knowledge_graph = extract
    monkeypatch.setattr(Neo4jWriter, "run", write)
    result = _build(ingest, ["stoneware", "empty", "porcelain"], advanced_kg, pipeline=pipeline)
    removed = [("find", "4:x:7")] + [("forget", older), ("delete", older)] * bool(older)
    if advanced_kg:
        assert steps == [
            *(("model", text) for text in ("stoneware", "empty", "porcelain")),
            *removed,
            ("write",),
            ("import", "0", "4:x:7"),
            ("import", "2", "4:x:7"),
        ]
        assert (result["nodes"], result["relationships"]) == (4, 2)
    else:
        assert steps == [*removed, ("write",)]


def test_a_failed_model_keeps_the_old_version(ingest):
    pipeline = _pipeline(ingest, Driver())
    pipeline.embedder.older_versions = None
    assert "model not found" in _build(ingest, ["kaolin"], pipeline=pipeline)["message"]

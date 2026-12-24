import asyncio
import importlib.util
import inspect
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest


INGEST = Path(__file__).resolve().parents[2] / "graphqna/ingest"


class Driver:
    """Writes down the Cypher that it gets."""

    def __init__(self):
        self.queries = []

    def execute_query(self, query_, database_=None, **parameters):
        self.queries.append((" ".join(query_.split()), database_, parameters))


class Neo4jWriter:
    """Like the one of neo4j-graphrag: an error from Neo4j is only a status."""

    result = SimpleNamespace(status="SUCCESS", metadata=None)

    def __init__(self, driver, neo4j_database=None):
        self.driver, self.neo4j_database = driver, neo4j_database

    async def run(self, graph, lexical_graph_config="default"):
        self.driver.queries.append(("write", graph))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class SimpleKGPipeline:
    """Runs only the splitter, the embedder and the writer."""

    graph = {"nodes": [], "relationships": []}

    def __init__(self, **kwargs):
        self.options = kwargs
        self.runs.append(self)

    async def run_async(self, text):
        self.chunks = (await self.options["text_splitter"].run(text)).chunks
        self.vectors = [self.options["embedder"].embed_query(chunk.text) for chunk in self.chunks]
        await self.options["kg_writer"].run(graph=self.graph)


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
        "neo4j_graphrag": {},
        "neo4j_graphrag.components": {},
        "neo4j_graphrag.components.kg_writer": {"Neo4jWriter": Neo4jWriter},
        "neo4j_graphrag.components.text_splitters": {},
        "neo4j_graphrag.components.text_splitters.base": {"TextSplitter": object},
        "neo4j_graphrag.components.types": {
            "TextChunk": SimpleNamespace,
            "TextChunks": SimpleNamespace,
            "Neo4jGraph": SimpleNamespace(model_validate=lambda graph: SimpleNamespace(**graph)),
        },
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
    for name in ("kg_builder", "versions", "kg_writer", "pipeline"):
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
    pipeline.embedder = SimpleNamespace(embedder=None)
    pipeline.versions = SimpleNamespace(
        start=lambda version, relationships: driver.queries.append(("start", version, relationships)),
        replace_older=lambda version, write_facts: (driver.queries.append(("replace", version)), write_facts("tx")),
    )
    pipeline.detected_schema = ingest.kg_builder.Schema(labels=[], relationshipTypes=[])
    pipeline.kg_builder = ingest.kg_builder.KnowledgeGraphBuilder(settings=SETTINGS)
    return pipeline


class Lock:
    def __init__(self, steps):
        self.steps = steps

    async def acquire(self):
        self.steps.append(("lock",))

    def release(self):
        self.steps.append(("release",))


def _build(ingest, chunks, advanced_kg=True, driver=None, pipeline=None):
    driver = driver or Driver()
    pipeline = pipeline or _pipeline(ingest, driver)
    document = SimpleNamespace(
        text=" ".join(chunks),
        metadata=SimpleNamespace(mime_type="text/markdown"),
        chunks=[
            SimpleNamespace(id=str(i), text=text, index=i, metadata={"element_id": f"4:x:{i}"})
            for i, text in enumerate(chunks)
        ],
    )
    return asyncio.run(pipeline._build_knowledge_graph(document, "v3", Lock(driver.queries), advanced_kg))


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


@pytest.mark.parametrize("cleanup_fails", [True, False])
@pytest.mark.parametrize("advanced_kg", [True, False])
@pytest.mark.parametrize(
    "refused",
    [
        SimpleNamespace(status="FAILURE", metadata={"error": "no procedure apoc.x"}),
        OSError("no procedure apoc.x"),
    ],
)
def test_a_graph_that_neo4j_refuses_is_an_error(ingest, monkeypatch, refused, advanced_kg, cleanup_fails):
    """The old version stays, and the nodes that were written go. They can be there without a link."""
    assert _build(ingest, ["stoneware"], advanced_kg)["status"] == "success"
    monkeypatch.setattr(Neo4jWriter, "result", refused)
    monkeypatch.setattr(SimpleKGPipeline, "graph", {"nodes": [SimpleNamespace(id="run:1", properties={})], "relationships": []})
    if cleanup_fails:
        monkeypatch.setattr(ingest.kg_writer.CheckedNeo4jWriter, "_remove", None)
    driver = Driver()
    result = _build(ingest, ["stoneware"], advanced_kg, driver)
    assert result["status"] == "error"
    assert "no procedure apoc.x" in result["message"]
    assert "replace" not in [query[0] for query in driver.queries]
    if not cleanup_fails:
        query = (
            "MATCH (n:__KGBuilder__) WHERE n.__tmp_internal_id IN $ids OR n.id IN $ids "
            "DETACH DELETE n"
        )
        assert driver.queries[-1] == (query, "kiln", {"ids": ["run:1"]})


@pytest.mark.parametrize("advanced_kg", [True, False])
def test_the_library_does_not_store_the_passages_again(ingest, advanced_kg):
    """It split the document itself, and every search found the same passages twice."""
    driver = Driver()
    _build(ingest, ["stoneware", "porcelain"], advanced_kg, driver)
    [run] = SimpleKGPipeline.runs
    given = [(chunk.text, chunk.index, chunk.metadata) for chunk in run.chunks]
    assert given == [
        ("stoneware", 0, {"stored_chunk": "4:x:0", "version": "v3"}),
        ("porcelain", 1, {"stored_chunk": "4:x:1", "version": "v3"}),
    ]
    assert all(run.vectors), "Neo4j refuses an empty vector"

    names = run.options["lexical_graph_config"]
    copies = {names["chunk_node_label"], names["document_node_label"]}
    assert len(copies) == 2 and copies.isdisjoint({"Chunk", "Document"}), "the index must not see the copies"
    assert all(label.startswith("__") for label in copies), "the kg methods hide only these labels from the model"
    assert names["node_to_chunk_relationship_type"] == "FROM_CHUNK"

    query, database, parameters = driver.queries[-2]
    assert (database, parameters) == ("kiln", {"version": "v3"})
    assert query.startswith(
        f"MATCH (copy:{names['chunk_node_label']} {{version: $version}}) "
        "MATCH (chunk) WHERE elementId(chunk) = copy.stored_chunk "
    )
    assert f"(copy)-[:PART_OF_DOCUMENT]->(document:{names['document_node_label']})" in query
    assert "MERGE (entity)-[:FROM_CHUNK]->(chunk)" in query
    assert query.endswith("DETACH DELETE copy, document")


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
    pipeline.vector_index = SimpleNamespace(check_settings=lambda: None)

    async def process(document, version, lock, advanced_kg):
        events.append(document.text)
        return {"status": "success"}

    pipeline._process_document = process
    pipeline.versions = SimpleNamespace(new_version=lambda: nullcontext("v3"))
    result = asyncio.run(pipeline.ingest_document(tmp_path / name, clear_database=True))
    assert events == cleared + ["stoneware"] * len(cleared)
    assert result["status"] == ("success" if cleared else "error")
    events.clear()
    asyncio.run(pipeline.ingest_document(tmp_path / name))
    assert "cleared" not in events


@pytest.mark.parametrize("graph", ["success", "error", RuntimeError("connection lost")])
@pytest.mark.parametrize("stored", ["success", "error", RuntimeError("connection lost")])
def test_only_a_document_with_its_graph_is_complete(ingest, monkeypatch, tmp_path, stored, graph):
    steps = []
    lock = Lock(steps)

    def outcome(status):
        if isinstance(status, Exception):
            raise status
        return {"status": status}

    async def embed(document):
        steps.append(("model",))
        return document

    def store(document, version):
        steps.append(("store", document.text, version))
        return outcome(stored)

    async def build(document, version, given_lock, advanced_kg):
        steps.append(("model",))
        await given_lock.acquire()
        steps.append(("graph", version))
        return outcome(graph)

    @contextmanager
    def new_version():
        # The next ingest waits until this one has read the file, so its text is not older
        (tmp_path / "a.md").write_text("new text")
        yield "v3"
        (tmp_path / "a.md").write_text("text of the next ingest")

    monkeypatch.setattr(ingest.pipeline, "WriteLock", lambda db: lock)
    pipeline = object.__new__(ingest.pipeline.IngestionPipeline)
    pipeline.chunker = SimpleNamespace(chunk_document=lambda document: document)
    pipeline.embedder = SimpleNamespace(embed_document_async=embed, store_document_embeddings=store)
    pipeline.versions = SimpleNamespace(
        new_version=new_version, finish=lambda document, version: steps.append(("finish", version))
    )
    pipeline._build_knowledge_graph = build
    pipeline.db = SimpleNamespace(get_database_stats=dict)
    pipeline.vector_index = SimpleNamespace(get_index_stats=dict, check_settings=lambda: None)
    (tmp_path / "a.md").write_text("old text")
    if RuntimeError in (type(stored), type(graph)) and stored != "error":
        with pytest.raises(RuntimeError):
            asyncio.run(pipeline.ingest_document(tmp_path / "a.md"))
    else:
        result = asyncio.run(pipeline.ingest_document(tmp_path / "a.md"))
        assert result["status"] == ("success" if stored == graph == "success" else "error")

    # The model is called without the lock, and the lock never stays
    expected = [("model",), ("lock",), ("store", "new text", "v3")]
    if not isinstance(stored, Exception):
        expected.append(("release",))
    if stored == "success":
        expected += [("model",), ("lock",), ("graph", "v3")]
        if graph == "success":
            expected.append(("finish", "v3"))
    assert steps == [*expected, ("release",)]


@pytest.mark.parametrize("advanced_kg", [True, False])
def test_the_old_version_goes_when_the_new_graph_is_stored(ingest, monkeypatch, advanced_kg):
    """A failure before that must not cost the old graph."""
    driver = Driver()
    pipeline = _pipeline(ingest, driver)

    def extract(text, schema):
        driver.queries.append(("model", text))
        return SimpleNamespace(nodes=["n"] * (text != "empty"), relationships=[])

    def write_facts(kg, source, version, tx):
        driver.queries.append(("import", source, version, tx))
        return 2, 1

    def node(id_, label, **properties):
        return SimpleNamespace(id=id_, label=label, properties=properties)

    def link(start, type_, end):
        return SimpleNamespace(start_node_id=start, type=type_, end_node_id=end)

    graph = {
        "nodes": [
            node("1", "Clay", name="Raku"),
            node("2", "City", name="Paris"),
            node("3", "Chunk"),
            node("4", "Clay", name="Raku"),
            node("5", "Person", name="Paris"),
        ],
        "relationships": [
            link("1", "NEEDS", "2"),
            link("4", "NEEDS", "2"),
            link("1", "NEEDS", "5"),
            link("2", "HAS", "1"),
            link("1", "FROM_CHUNK", "3"),
            link("3", "NEXT", "1"),
        ],
    }
    monkeypatch.setattr(SimpleKGPipeline, "graph", graph)
    pipeline.kg_builder.extract_knowledge_graph = extract
    pipeline.kg_importer = SimpleNamespace(import_knowledge_graph=write_facts)
    result = _build(ingest, ["stoneware", "empty", "porcelain"], advanced_kg, driver, pipeline)
    ours = ("model", "start", "replace", "import")
    steps = [query if query[0] in ours else query[0][:5] for query in driver.queries]
    # The city and the person are two entities
    keys = [
        "(City Paris) -HAS-> (Clay Raku)",
        "(Clay Raku) -NEEDS-> (City Paris)",
        "(Clay Raku) -NEEDS-> (Person Paris)",
    ]
    start = ("start", "v3", keys)
    write = ["lock", start, "write", "MATCH", ("replace", "v3")]
    if advanced_kg:
        model = [("model", text) for text in ("stoneware", "empty", "porcelain")]
        assert steps == [*model, *write, ("import", "0", "v3", "tx"), ("import", "2", "v3", "tx")]
        assert (result["nodes"], result["relationships"]) == (4, 2)
    else:
        assert steps == write


def test_a_failed_model_keeps_the_old_version(ingest):
    driver = Driver()
    assert "model not found" in _build(ingest, ["kaolin"], driver=driver)["message"]
    assert driver.queries == []


@pytest.mark.parametrize("advanced_kg", [True, False])
def test_an_ingest_that_was_overtaken_writes_nothing(ingest, advanced_kg):
    driver = Driver()
    pipeline = _pipeline(ingest, driver)

    def start(version, relationships):
        raise RuntimeError("a later ingest has finished")

    pipeline.versions.start = start
    result = _build(ingest, ["stoneware"], advanced_kg, driver, pipeline)
    assert result["status"] == "error" and "a later ingest has finished" in result["message"]
    assert driver.queries == [("lock",)]


def test_facts_are_counted_once_when_the_transaction_runs_again(ingest):
    """The driver repeats it after a deadlock."""
    pipeline = _pipeline(ingest, Driver())
    pipeline.kg_builder.extract_knowledge_graph = lambda text, schema: SimpleNamespace(nodes=["n"])
    pipeline.kg_importer = SimpleNamespace(import_knowledge_graph=lambda *arguments: (2, 1))
    pipeline.versions.replace_older = lambda version, write_facts: [write_facts("tx"), write_facts("tx")]
    result = _build(ingest, ["stoneware"], pipeline=pipeline)
    assert (result["nodes"], result["relationships"]) == (2, 1)


def test_an_index_with_other_settings_stops_the_ingest_first(ingest, tmp_path):
    (tmp_path / "a.md").write_text("stoneware")

    def check():
        raise ValueError("The vector index has 1536 dimensions")

    pipeline = object.__new__(ingest.pipeline.IngestionPipeline)
    pipeline.db = pipeline._process_document = None
    pipeline.versions = SimpleNamespace(new_version=lambda: nullcontext("v3"))
    pipeline.vector_index = SimpleNamespace(check_settings=check)
    result = asyncio.run(pipeline.ingest_document(tmp_path / "a.md", clear_database=True))
    assert (result["status"], result["message"]) == ("error", "The vector index has 1536 dimensions")


def test_the_schema_is_tried_again_after_a_failed_call(ingest):
    """One failed call made "Entity" the only type for all files of a run."""
    answers = [ConnectionError("overloaded"), "Clay", "Glaze"]
    prompts = []

    def ask(kind, messages):
        if kind is ingest.kg_builder.KnowledgeGraph:
            prompts.append(messages[0])
            return kind(nodes=[], relationships=[])
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return kind(labels=[answer], relationshipTypes=["NEEDS"])

    pipeline = _pipeline(ingest, Driver())
    pipeline.detected_schema = None
    pipeline.kg_builder.llm = SimpleNamespace(
        with_structured_output=lambda kind: SimpleNamespace(invoke=lambda messages: ask(kind, messages))
    )
    for _ in range(3):
        assert _build(ingest, ["stoneware"], pipeline=pipeline)["status"] == "success"
    assert ["Schema to follow" in prompt for prompt in prompts] == [False, True, True]
    assert ["Node Types: Clay" in prompt for prompt in prompts] == [False, True, True]
    assert answers == ["Glaze"], "the third document uses the schema of the second"

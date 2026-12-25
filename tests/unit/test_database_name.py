import importlib.util
import sys
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest


PACKAGE = Path(__file__).resolve().parents[2] / "graphqna"
SETTINGS = SimpleNamespace(
    neo4j=SimpleNamespace(database="kiln"),
    llm=SimpleNamespace(model="m", embedding_model="e", api_key="unused", temperature=0),
    vector=SimpleNamespace(
        index_name="document-chunks", embedding_property="embedding", dimensions=3, similarity_function="cosine"
    ),
    graph=SimpleNamespace(chunk_label="Chunk"),
    domain_name="Kiln",
    domain_prompts={},
    response_templates={},
)
RETRIEVAL = ("base", "vector", "graph", "kg", "enhanced_kg", "hybrid_retriever", "service")


class Session:
    def run(self, query, **parameters):
        return SimpleNamespace(data=lambda: [])


class Database:
    def __init__(self, *args, **kwargs):
        pass

    def get_driver(self):
        return "driver"

    def check_index_exists(self, name):
        return False

    def session(self):
        return nullcontext(Session())

    def execute_read(self, query, params):
        return [{"name": "document-chunks"}]


@pytest.fixture
def app(monkeypatch):
    """The modules that use neo4j-graphrag, and the database name of each call to it."""
    calls = []

    def called(name):
        def call(*args, neo4j_database=None, **kwargs):
            calls.append((name, neo4j_database))
            if len(kwargs.get("ids", [])) > 1:
                raise RuntimeError("try them one by one")

        return call

    def retriever(name):
        class Retriever:
            def __init__(self, driver, **kwargs):
                self.driver = driver
                called(name)(**kwargs)

        return Retriever

    keep = lambda *args, **kwargs: SimpleNamespace(**kwargs)
    stubs = {
        "langchain_openai": {"ChatOpenAI": keep},
        "neo4j": {"READ_ACCESS": "READ", "WRITE_ACCESS": "WRITE"},
        "neo4j_graphrag": {},
        "neo4j_graphrag.embeddings": {"OpenAIEmbeddings": keep},
        "neo4j_graphrag.generation": {"GraphRAG": keep, "RagTemplate": keep},
        "neo4j_graphrag.indexes": {
            name: called(name) for name in ("create_vector_index", "drop_index_if_exists", "upsert_vectors")
        },
        "neo4j_graphrag.llm": {"OpenAILLM": keep},
        "neo4j_graphrag.retrievers": {
            name: retriever(name) for name in ("VectorRetriever", "VectorCypherRetriever", "Text2CypherRetriever")
        },
        "neo4j_graphrag.types": {
            "EntityType": SimpleNamespace(NODE="node", RELATIONSHIP="relationship"),
            "RetrieverResultItem": keep,
        },
        "graphqna.db": {"Neo4jDatabase": Database},
        "graphqna.db.neo4j": {"Neo4jDatabase": Database, "DatabaseError": Exception},
        "graphqna.retrieval": {},
    }
    for name, content in stubs.items():
        module = ModuleType(name)
        module.__dict__.update(content)
        monkeypatch.setitem(sys.modules, name, module)
    app = SimpleNamespace(calls=calls)
    for name in ("cypher", "db.vector_index", *("retrieval." + part for part in RETRIEVAL)):
        path = PACKAGE / f"{name.replace('.', '/')}.py"
        spec = importlib.util.spec_from_file_location(f"graphqna.{name}", path)
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        setattr(app, name.split(".")[-1], module)
    return app


def test_the_vector_index_uses_the_configured_database(app):
    index = app.vector_index.VectorIndex(db=Database(), settings=SETTINGS)
    assert index.ensure_index_exists() and index.drop_index()
    assert index.upsert_node_embedding("a", [1]) and index.upsert_relationship_embedding("r", [1])
    assert index.batch_upsert_embeddings(["a", "b"], [[1], [2]]) == (2, 2)
    names = ["create_vector_index", "drop_index_if_exists"] + ["upsert_vectors"] * 5
    assert app.calls == [(name, "kiln") for name in names]


@pytest.mark.parametrize(
    "found, problem",
    [
        ([], None),
        ([(3, ["embedding"])], None),
        ([(3, ["embedding", "year"])], None),
        ([(None, ["embedding"])], None),  # An index can accept every length
        ([(2, ["embedding"])], "has 2 dimensions, EMBEDDING_DIMENSIONS is 3"),
        ([(4, ["embedding"])], "has 4 dimensions, EMBEDDING_DIMENSIONS is 3"),
        ([(3, ["vector"])], "is for the property vector, EMBEDDING_PROPERTY is embedding"),
        # The search uses the first one, which has the configured name
        ([(3, ["embedding"]), (2, ["embedding"])], None),
    ],
)
def test_the_index_must_fit_the_settings(app, found, problem):
    asked = []

    def execute_read(query, params):
        asked.append((query, params))
        return [
            {
                "properties": properties,
                "options": {"indexConfig": {"vector.dimensions": length} if length else {}},
            }
            for length, properties in found
        ]

    index = app.vector_index.VectorIndex(db=SimpleNamespace(execute_read=execute_read), settings=SETTINGS)
    if problem is None:
        index.check_settings()
    else:
        with pytest.raises(app.vector_index.VectorIndexError) as error:
            index.check_settings()
        assert str(error.value) == (
            f"The vector index {problem}. To change the index, run "
            '"python -m graphqna db --reset-vector-index" and ingest all documents again.'
        )
    query = (
        "SHOW INDEXES YIELD name, type, entityType, labelsOrTypes, properties, options "
        "WHERE name = $name OR (type = 'VECTOR' AND entityType = 'NODE' "
        "AND labelsOrTypes = [$label] AND properties = [$property]) "
        "RETURN name, properties, options ORDER BY name = $name DESC"
    )
    assert asked == [(query, {"name": "document-chunks", "label": "Chunk", "property": "embedding"})]


@pytest.mark.parametrize(
    "old",
    [
        {"old-chunks": ("Chunk", "embedding", 2)},
        {"document-chunks": ("Chunk", "embedding", 2)},
        {"document-chunks": ("Chunk", "vector", 3), "old-chunks": ("Chunk", "embedding", 2)},
    ],
)
def test_a_reset_replaces_the_index_that_the_search_uses(app, monkeypatch, old):
    """With a new VECTOR_INDEX_NAME, the old index stayed, and the reset reported success."""
    others = {"pages": ("Page", "embedding", 2), "years": ("Chunk", "year", 2)}
    indexes = {**others, **old}

    def execute_read(query, params):
        found = [
            {"name": name, "properties": [key], "options": {"indexConfig": {"vector.dimensions": length}}}
            for name, (label, key, length) in indexes.items()
            if name == params["name"] or (label, key) == (params["label"], params["property"])
        ]
        return sorted(found, key=lambda index: index["name"] != params["name"])

    def create(driver, name, label, embedding_property, dimensions, **kwargs):
        # Like IF NOT EXISTS in Neo4j: there is only one index for a label and a property
        if name not in indexes and (label, embedding_property) not in [index[:2] for index in indexes.values()]:
            indexes[name] = (label, embedding_property, dimensions)

    monkeypatch.setattr(app.vector_index, "create_vector_index", create)
    monkeypatch.setattr(
        app.vector_index, "drop_index_if_exists", lambda driver, name, **kwargs: indexes.pop(name, None)
    )
    db = SimpleNamespace(
        execute_read=execute_read, check_index_exists=indexes.__contains__, get_driver=lambda: "driver"
    )
    index = app.vector_index.VectorIndex(db=db, settings=SETTINGS)
    with pytest.raises(app.vector_index.VectorIndexError):
        index.check_settings()
    assert index.drop_index() and index.ensure_index_exists()
    assert indexes == {**others, "document-chunks": ("Chunk", "embedding", 3)}
    index.check_settings()


def test_the_questions_use_the_configured_database(app):
    service = app.service.RetrievalService(db=Database(), settings=SETTINGS)
    for method in ("vector", "graphrag", "kg"):
        service.get_retriever(method)
    names = ["VectorRetriever", "VectorCypherRetriever", "Text2CypherRetriever"]
    assert app.calls == [(name, "kiln") for name in names]


@pytest.mark.parametrize("as_text", [True, False])
@pytest.mark.parametrize(
    "reason, answer",
    [
        ("Connection refused", "Error: Connection refused"),
        (
            "No index with name document-chunks found",
            "Error: No index with name document-chunks found in the database 'kiln'. Run `graphqna ingest` first.",
        ),
    ],
)
def test_a_method_that_cannot_start_says_why(app, monkeypatch, as_text, reason, answer):
    """The API passes the method as an enum member, the command line as text."""

    def fail(**kwargs):
        raise RuntimeError(reason)

    monkeypatch.setattr(app.service, "VectorRetriever", fail)
    method = app.service.RetrievalMethod.VECTOR
    service = app.service.RetrievalService(db=Database(), settings=SETTINGS)
    response = service.answer_question("Which clay?", method=method.value if as_text else method)
    assert (response.answer, response.retrieval_method) == (answer, "vector")
    assert f"Error: {response.metadata['error']}" == answer

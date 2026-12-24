import importlib.util
import sys
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

INGEST = Path(__file__).resolve().parents[2] / "graphqna/ingest"
# "unknown" keeps what was there before graphqna wrote this list
ADD = (
    "SET {0}.__documents = [id IN coalesce({0}.__documents, ['unknown']) "
    "WHERE id <> $document_id] + $document_id"
)


@pytest.fixture
def ingest(monkeypatch):
    """The importer and the models, without the Neo4j and OpenAI libraries."""
    stubs = {
        "neo4j": {"Result": object},
        "langchain_openai": {"ChatOpenAI": object},
        "graphqna.db": {"Neo4jDatabase": object},
        "graphqna.ingest": {},
    }
    for name, content in stubs.items():
        module = ModuleType(name)
        module.__dict__.update(content)
        monkeypatch.setitem(sys.modules, name, module)
    for name in ("kg_builder", "kg_importer"):
        spec = importlib.util.spec_from_file_location(
            f"graphqna.ingest.{name}", INGEST / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
    return module


def _import(ingest, nodes=(), relationships=(), document_id="4:x:7"):
    """Import a graph and return each query with its parameters."""
    sent = []

    def run(query, **parameters):
        sent.append((" ".join(query.split()), parameters))
        counters = SimpleNamespace(nodes_created=1, relationships_created=1, properties_set=1)
        return SimpleNamespace(consume=lambda: SimpleNamespace(counters=counters))

    @contextmanager
    def session():
        yield SimpleNamespace(run=run)

    importer = ingest.KnowledgeGraphImporter(db=SimpleNamespace(session=session), settings=object())
    graph = ingest.KnowledgeGraph(nodes=list(nodes), relationships=list(relationships))
    assert importer.import_knowledge_graph(graph, "chunk1", document_id) == (len(nodes), len(relationships))
    return sent


def _properties(ingest, **values):
    return [
        ingest.Property(key=key if key[0] == "_" else key.replace("_", " "), value=value)
        for key, value in values.items()
    ]


def test_the_model_cannot_replace_the_ids_of_a_node(ingest):
    given = _properties(ingest, ID="42", source_id="other", role="potter", __documents="x")
    node = ingest.Node(id="Ada", type="Person", properties=given)
    [(_, parameters)] = _import(ingest, nodes=[node])
    assert parameters["id"] == "Ada"
    assert parameters["properties"] == {
        "id": "Ada",
        "name": "Ada",
        "role": "potter",
        "sourceId": "chunk1",
    }


def test_a_name_from_the_model_is_still_used(ingest):
    node = ingest.Node(id="Ada", type="Person", properties=_properties(ingest, name="Ada L."))
    [(_, parameters)] = _import(ingest, nodes=[node])
    assert parameters["properties"]["name"] == "Ada L."


def test_a_relationship_creates_the_nodes_that_are_missing(ingest):
    relationship = ingest.Relationship(
        source=ingest.Node(id="Ada", type="Person", properties=_properties(ingest, id="42")),
        target=ingest.Node(id="Kiln", type="Tool"),
        type="USES",
        properties=_properties(ingest, source_id="other", since="May", __documents="x"),
    )
    [(query, parameters)] = _import(ingest, relationships=[relationship])
    # ON CREATE only: a node that exists keeps its own details
    assert query.startswith(
        "MERGE (source:Person {id: $source_id}) ON CREATE SET source += $source_properties, source.__documents = [] "
        "MERGE (target:Tool {id: $target_id}) ON CREATE SET target += $target_properties, target.__documents = [] "
        "MERGE (source)-[r:USES]->(target) ON CREATE SET r += $properties, r.__documents = [] "
        "ON MATCH SET r += $properties SET source.__documents = "
    )
    assert [variable for variable in ("source", "target", "r") if ADD.format(variable) in query] == ["source", "target", "r"]
    assert parameters == {
        "source_id": "Ada",
        "target_id": "Kiln",
        "source_properties": {"id": "Ada", "name": "Ada", "sourceId": "chunk1"},
        "target_properties": {"id": "Kiln", "name": "Kiln", "sourceId": "chunk1"},
        "properties": {"since": "May", "sourceId": "chunk1"},
        "document_id": "4:x:7",
    }


@pytest.mark.parametrize("document_id, stored", [("4:x:7", "4:x:7"), (None, "unknown")])
def test_a_node_knows_its_documents(ingest, document_id, stored):
    node = ingest.Node(id="Ada", type="Person")
    [(query, parameters)] = _import(ingest, nodes=[node], document_id=document_id)
    assert query == (
        "MERGE (n:Person {id: $id}) ON CREATE SET n += $properties, n.__documents = [] "
        f"ON MATCH SET n += $properties {ADD.format('n')} RETURN n"
    )
    assert parameters["document_id"] == stored


def test_only_facts_without_another_document_are_forgotten(ingest):
    sent = []
    db = SimpleNamespace(execute_write=lambda query, params: sent.append((" ".join(query.split()), params)))
    ingest.KnowledgeGraphImporter(db=db, settings=object()).forget_documents(["4:x:1", "4:x:2"])
    rest = (
        "WHERE any(id IN x.__documents WHERE id IN $document_ids) "
        "SET x.__documents = [id IN x.__documents WHERE NOT id IN $document_ids] "
        "WITH x WHERE size(x.__documents) = 0"
    )
    params = {"document_ids": ["4:x:1", "4:x:2"]}
    assert sent == [
        (f"MATCH ()-[x]->() {rest} DELETE x", params),
        (f"MATCH (x) {rest} DETACH DELETE x", params),
    ]

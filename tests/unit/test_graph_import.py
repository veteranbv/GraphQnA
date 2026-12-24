import importlib.util
import sys
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

INGEST = Path(__file__).resolve().parents[2] / "graphqna/ingest"
# "unknown" keeps what was there before graphqna wrote this list
ADD = (
    "SET {0}.__versions = [v IN coalesce({0}.__versions, ['unknown']) "
    "WHERE v <> $version] + $version"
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
    for name in ("kg_builder", "versions", "kg_importer"):
        spec = importlib.util.spec_from_file_location(
            f"graphqna.ingest.{name}", INGEST / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
    return module


def _import(ingest, nodes=(), relationships=(), version="v3", error=None, in_transaction=False, skipped=0):
    """Import a graph and return each query with its parameters."""
    sent = []

    def run(query, **parameters):
        if error:
            raise error
        sent.append((" ".join(query.split()), parameters))
        counters = SimpleNamespace(nodes_created=1, relationships_created=1, properties_set=1)
        return SimpleNamespace(consume=lambda: SimpleNamespace(counters=counters))

    @contextmanager
    def session():
        yield SimpleNamespace(run=run)

    importer = ingest.KnowledgeGraphImporter(db=SimpleNamespace(session=session), settings=object())
    graph = ingest.KnowledgeGraph(nodes=list(nodes), relationships=list(relationships))
    if in_transaction:
        importer.db = None
        imported = importer.import_knowledge_graph(graph, "chunk1", version, SimpleNamespace(run=run))
    else:
        imported = importer.import_knowledge_graph(graph, "chunk1", version)
    assert imported == (len(nodes) - skipped, len(relationships) - skipped)
    return sent


def _properties(ingest, **values):
    return [
        ingest.Property(key=key if key[0] == "_" else key.replace("_", " "), value=value)
        for key, value in values.items()
    ]


def test_the_model_cannot_replace_the_ids_of_a_node(ingest):
    given = _properties(ingest, ID="42", source_id="other", role="potter", __versions="x")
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
        properties=_properties(ingest, source_id="other", since="May", __versions="x"),
    )
    [(query, parameters)] = _import(ingest, relationships=[relationship])
    # ON CREATE only: a node that exists keeps its own details
    assert query.startswith(
        "MERGE (source:Person {id: $source_id}) ON CREATE SET source += $source_properties, source.__versions = [] "
        "MERGE (target:Tool {id: $target_id}) ON CREATE SET target += $target_properties, target.__versions = [] "
        "MERGE (source)-[r:USES]->(target) ON CREATE SET r += $properties, r.__versions = [] "
        "ON MATCH SET r += $properties SET source.__versions = "
    )
    assert [variable for variable in ("source", "target", "r") if ADD.format(variable) in query] == ["source", "target", "r"]
    assert parameters == {
        "source_id": "Ada",
        "target_id": "Kiln",
        "source_properties": {"id": "Ada", "name": "Ada", "sourceId": "chunk1"},
        "target_properties": {"id": "Kiln", "name": "Kiln", "sourceId": "chunk1"},
        "properties": {"since": "May", "sourceId": "chunk1"},
        "version": "v3",
    }


@pytest.mark.parametrize("version, stored", [("v3", "v3"), (None, "unknown")])
def test_a_node_knows_its_versions(ingest, version, stored):
    node = ingest.Node(id="Ada", type="Person")
    [(query, parameters)] = _import(ingest, nodes=[node], version=version)
    assert query == (
        "MERGE (n:Person {id: $id}) ON CREATE SET n += $properties, n.__versions = [] "
        f"ON MATCH SET n += $properties {ADD.format('n')} RETURN n"
    )
    assert parameters["version"] == stored


def _fact(ingest, type_="USES", key="since"):
    node = ingest.Node(id="Ada", type="Person", properties=[ingest.Property(key=key, value="x")])
    link = ingest.Relationship(source=node, target=node, type=type_, properties=node.properties)
    return {"nodes": [node], "relationships": [link]}


def test_the_facts_are_written_in_the_given_transaction(ingest):
    assert _import(ingest, **_fact(ingest), in_transaction=True) == _import(ingest, **_fact(ingest))


@pytest.mark.parametrize("kind", ["nodes", "relationships"])
def test_an_error_of_the_database_ends_the_transaction(ingest, kind):
    """The caller must not commit half of the facts, because the old ones are deleted before."""
    fact = {kind: _fact(ingest)[kind]}
    with pytest.raises(OSError):
        _import(ingest, **fact, error=OSError("connection lost"), in_transaction=True)


def test_a_text_that_cannot_be_sent_costs_only_one_fact(ingest):
    error = UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed")
    assert _import(ingest, **_fact(ingest), error=error, in_transaction=True, skipped=1) == []


def test_a_type_that_is_no_identifier_costs_only_one_fact(ingest):
    node = ingest.Node(id="Ada", type="42")
    link = ingest.Relationship(source=node, target=node, type="USES", properties=[])
    assert _import(ingest, nodes=[node], relationships=[link], in_transaction=True, skipped=1) == []


@pytest.mark.parametrize("key", ["", "a\0b"])
def test_a_property_that_neo4j_refuses_is_left_out(ingest, key):
    (_, node), (_, link) = _import(ingest, **_fact(ingest, key=key), in_transaction=True)
    assert node["properties"] == {"id": "Ada", "name": "Ada", "sourceId": "chunk1"}
    assert link["properties"] == {"sourceId": "chunk1"}

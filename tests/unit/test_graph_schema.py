import importlib.util
import re
import sys
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

PACKAGE = Path(__file__).resolve().parents[2] / "graphqna"


class Session:
    """Answers like Neo4j 2026.10. The WHERE of the queries is not applied."""

    def __init__(self, properties, relationships):
        self.properties, self.relationships = properties, relationships
        self.queries = []

    def run(self, query):
        self.queries.append(" ".join(query.split()))
        rows = self.properties if "nodeTypeProperties" in query else self.relationships
        return SimpleNamespace(data=lambda: rows)


@pytest.fixture
def load(monkeypatch):
    """Load a module of the retrieval package without the Neo4j and OpenAI libraries."""
    stubs = {
        "neo4j_graphrag": {},
        "neo4j_graphrag.embeddings": {"OpenAIEmbeddings": object},
        "neo4j_graphrag.generation": {"GraphRAG": object, "RagTemplate": SimpleNamespace},
        "neo4j_graphrag.llm": {"OpenAILLM": lambda **kwargs: None},
        "neo4j_graphrag.retrievers": {"Text2CypherRetriever": object, "VectorCypherRetriever": object},
        "neo4j_graphrag.types": {"RetrieverResultItem": object},
        "graphqna.db": {"Neo4jDatabase": object},
        "graphqna.retrieval": {},
        "graphqna.retrieval.base": {"BaseRetriever": object},
    }
    for name, content in stubs.items():
        module = ModuleType(name)
        module.__dict__.update(content)
        monkeypatch.setitem(sys.modules, name, module)

    def load(name):
        spec = importlib.util.spec_from_file_location(f"graphqna_{name}", PACKAGE / f"retrieval/{name}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    return load


def _schema(load, session):
    retriever = object.__new__(load("kg").KnowledgeGraphRetriever)
    retriever.db = SimpleNamespace(session=lambda: nullcontext(session))
    retriever.settings = SimpleNamespace(domain_prompts={}, fallback_schema="the example schema")
    return retriever._get_kg_schema()


def test_the_model_gets_every_label_type_and_relationship(load):
    """Labels came out as Task__Entity____KGBuilder__, and relationships of entities were missing."""
    session = Session(
        [
            {"label": "Role", "name": "name", "type": "String"},
            {"label": "Task", "name": "minutes", "type": "Long"},
            {"label": "Task", "name": "minutes", "type": "String"},
            {"label": "Task", "name": "name", "type": "String"},
            {"label": "Task", "name": "price", "type": "Double"},
        ],
        [
            {"source": "Process", "type": "REQUIRES", "target": "Feature"},
            {"source": "Task", "type": "PERFORMED_BY", "target": "Role"},
            {"source": "Task", "type": "REQUIRES", "target": "Feature"},
        ],
    )
    assert _schema(load, session) == (
        "Node properties:\n"
        "Role {name: STRING}\n"
        "Task {minutes: INTEGER, name: STRING, price: FLOAT}\n"
        "\n"
        "The relationships:\n"
        "(:Process)-[:REQUIRES]->(:Feature)\n"
        "(:Task)-[:PERFORMED_BY]->(:Role)\n"
        "(:Task)-[:REQUIRES]->(:Feature)\n"
    )


def test_the_schema_comes_from_the_whole_database(load):
    session = Session([], [])
    _schema(load, session)
    nodes, relationships = session.queries
    assert "CALL db.schema.nodeTypeProperties() YIELD nodeLabels, propertyName, propertyTypes" in nodes
    assert "NOT label STARTS WITH '__'" in nodes and "NOT name IN ['embedding', 'text']" in nodes
    assert relationships.startswith("MATCH (a)-[r]->(b) WITH DISTINCT labels(a) AS sources, type(r) AS type")
    assert "NOT source STARTS WITH '__' AND NOT target STARTS WITH '__'" in relationships
    assert "LIMIT" not in nodes + relationships


def test_without_a_connection_the_model_gets_the_configured_schema(load):
    session = SimpleNamespace(run=lambda query: 1 / 0)
    assert _schema(load, session) == "the example schema"


def test_graphrag_shows_each_relationship_in_its_direction():
    """The pattern has no arrow, so (entity) is not always the start of the relationship."""
    code = (PACKAGE / "retrieval/graph.py").read_text()
    query = " ".join(re.search(r'retrieval_query = """(.*?)"""', code, re.S).group(1).split())
    assert "startNode(rel) AS source, endNode(rel) AS target" in query
    links = query[query.index("source_type:") : query.index("}) as relationships")]
    assert links.strip().split(", ") == [
        "source_type: labels(source)",
        "source: properties(source)",
        "source_id: elementId(source)",
        "relationship: type(rel)",
        "target_type: labels(target)",
        "target: properties(target)",
        "target_id: elementId(target)",
    ]
    assert "type(rel) <> 'FROM_CHUNK'" in query

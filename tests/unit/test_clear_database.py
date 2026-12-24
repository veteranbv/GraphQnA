import importlib.util
import sys
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

PATH = Path(__file__).resolve().parents[2] / "graphqna/db/neo4j.py"


class FakeServer:
    """Like Neo4j, it shows a change to other sessions once the query is done."""

    def __init__(self, nodes, deletes=True):
        self.nodes = nodes
        self.deletes = deletes

    def session(self, **kwargs):
        return FakeSession(self)

    def verify_connectivity(self):
        pass


class FakeSession:
    def __init__(self, server):
        self.server = server

    def close(self):
        pass

    def run(self, query, *args, **kwargs):
        return FakeResult(self.server, query)


class FakeResult:
    def __init__(self, server, query):
        self.server = server
        self.query = query

    def consume(self):
        if "DELETE" in self.query and self.server.deletes:
            self.server.nodes = 0

    def single(self):
        return {"count": self.server.nodes}


@pytest.fixture
def make_database(monkeypatch):
    """Load neo4j.py without the Neo4j package."""
    driver = ModuleType("neo4j")
    for name in (
        "Driver Session Result Transaction WRITE_ACCESS "
        "AsyncDriver AsyncSession AsyncTransaction"
    ).split():
        setattr(driver, name, object)
    monkeypatch.setitem(sys.modules, "neo4j", driver)

    def make(server):
        driver.GraphDatabase = type(
            "GraphDatabase", (), {"driver": staticmethod(lambda *args, **kwargs: server)}
        )
        spec = importlib.util.spec_from_file_location("graphqna_neo4j", PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.Neo4jDatabase(), module.QueryError

    return make


def test_clear_waits_until_the_nodes_are_deleted(make_database):
    """It counted too early, so it emptied the database and then failed."""
    server = FakeServer(nodes=5)
    database, _ = make_database(server)
    database.clear_database()
    assert server.nodes == 0


def test_clear_fails_when_nodes_remain(make_database):
    database, query_error = make_database(FakeServer(nodes=5, deletes=False))
    with pytest.raises(query_error, match="5 nodes remaining"):
        database.clear_database()


def test_a_node_with_two_labels_is_counted_once(make_database):
    database, _ = make_database(FakeServer(nodes=0))
    rows = {
        "labels(n)": [{"labels": ["Glaze", "Entity"], "count": 3}, {"labels": [], "count": 2}],
        "type(r)": [{"type": "MELTS_AT", "count": 4}],
    }
    database.session = lambda: nullcontext(
        SimpleNamespace(
            run=lambda query: SimpleNamespace(
                data=lambda: next(result for part, result in rows.items() if part in query)
            )
        )
    )
    stats = database.get_database_stats()
    assert (stats["total_nodes"], stats["total_relationships"]) == (5, 4)
    assert stats["node_counts_by_label"] == {"Glaze": 3, "Entity": 3}

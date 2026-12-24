import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from graphqna.cypher import READ_ACCESS, WriteQueryError, run_read_only

ROOT = Path(__file__).resolve().parents[2]


class FakeSession:
    def __init__(self, query_type):
        self.query_type = query_type
        self.executed = []

    def run(self, cypher):
        if cypher.startswith("EXPLAIN "):
            summary = SimpleNamespace(query_type=self.query_type)
            return SimpleNamespace(consume=lambda: summary)
        self.executed.append(cypher)
        return SimpleNamespace(data=lambda: [{"name": "Feature A"}])


def test_a_read_query_runs_and_returns_its_rows():
    session = FakeSession("r")
    cypher = "MATCH (f:Feature) RETURN f.name AS name"
    assert run_read_only(session, cypher) == [{"name": "Feature A"}]
    assert session.executed == [cypher]


@pytest.mark.parametrize("query_type", ["w", "rw", "s", None])
def test_anything_else_is_refused_before_it_runs(query_type):
    session = FakeSession(query_type)
    with pytest.raises(WriteQueryError):
        run_read_only(session, "MATCH (n) DETACH DELETE n")
    assert session.executed == []


def test_the_enhanced_retriever_only_runs_generated_cypher_read_only():
    tree = ast.parse((ROOT / "graphqna/retrieval/enhanced_kg.py").read_text())
    execute = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_execute_cypher"
    )
    body = ast.unparse(execute)
    assert READ_ACCESS == "READ"
    assert "self.db.session(access_mode=READ_ACCESS)" in body
    assert "run_read_only(session, cypher)" in body
    assert "session.run(" not in body

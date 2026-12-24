import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from graphqna.cypher import (
    READ_ACCESS,
    CheckedDriver,
    ExternalAccessError,
    WriteQueryError,
    run_read_only,
)

ROOT = Path(__file__).resolve().parents[2]


def step(operator, details="", *children):
    """One step of a plan, as Neo4j 2026.10 returns it."""
    return {
        "operatorType": f"{operator}@neo4j",
        "args": {"Details": details},
        "children": list(children),
    }


HARMLESS = step("ProduceResults", "name", step("NodeByLabelScan", "f:Feature"))


class FakeSession:
    def __init__(self, query_type="r", plan=HARMLESS):
        self.summary = SimpleNamespace(query_type=query_type, plan=plan)
        self.executed = []

    def run(self, cypher):
        if cypher.startswith("EXPLAIN "):
            return SimpleNamespace(consume=lambda: self.summary)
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


@pytest.mark.parametrize(
    "plan",
    [
        step("LoadCSV", "row"),
        step("ProduceResults", "r", step("Apply", "", step("AllNodesScan", "n"), step("LoadCSV", "r"))),
        step("ProcedureCall", "apoc.load.json($autostring_0) :: (value :: MAP)"),
        step("Projection", "apoc.cypher.runFirstColumnSingle($autostring_0, {}) AS x"),
        step("Filter", "size(genai.vector.encode($autostring_0, $autostring_1, {})) = $autoint_2"),
        step("Projection", "ai.text.completion($autostring_0, $autostring_1, {}) AS x"),
        {"operatorType": "ProcedureCall"},
    ],
)
def test_a_query_that_can_reach_outside_is_refused_before_it_runs(plan):
    """LOAD CSV read an internal web address, and its content was in the answer."""
    session = FakeSession(plan=plan)
    with pytest.raises(ExternalAccessError):
        run_read_only(session, "LOAD CSV FROM 'http://10.0.0.5/' AS row RETURN row")
    assert session.executed == []


def test_a_db_procedure_is_allowed():
    session = FakeSession(plan=step("ProcedureCall", "db.labels() :: (label :: STRING)"))
    run_read_only(session, "CALL db.labels()")
    assert session.executed == ["CALL db.labels()"]


def test_a_variable_named_ai_is_allowed():
    plan = step("Projection", "cache[ai.name] AS `ai.name`, size(cache[ai.text]) AS `size(ai.text)`")
    session = FakeSession(plan=plan)
    run_read_only(session, "MATCH (ai) RETURN ai.name, size(ai.text)")
    assert len(session.executed) == 1


class FakeDriver:
    def __init__(self, summary):
        self.summary = summary
        self.calls = []

    def execute_query(self, query_, **options):
        self.calls.append((query_, options))
        if query_.startswith("EXPLAIN "):
            return [], self.summary, []
        return ["record"], None, ["name"]


def test_the_checked_driver_plans_a_query_before_it_runs():
    driver = FakeDriver(SimpleNamespace(query_type="r", plan=HARMLESS))
    options = {"database_": "neo4j", "routing_": "r"}
    records, _, _ = CheckedDriver(driver).execute_query(query_="MATCH (n) RETURN n", **options)
    assert records == ["record"]
    assert driver.calls == [
        ("EXPLAIN MATCH (n) RETURN n", options),
        ("MATCH (n) RETURN n", options),
    ]


@pytest.mark.parametrize(
    "query_type, plan, error",
    [("rw", HARMLESS, WriteQueryError), ("r", step("LoadCSV", "row"), ExternalAccessError)],
)
def test_the_checked_driver_refuses_the_same_queries(query_type, plan, error):
    driver = FakeDriver(SimpleNamespace(query_type=query_type, plan=plan))
    with pytest.raises(error):
        CheckedDriver(driver).execute_query(query_="LOAD CSV FROM 'x' AS row RETURN row")
    assert [query for query, _ in driver.calls] == [
        "EXPLAIN LOAD CSV FROM 'x' AS row RETURN row"
    ]


def test_the_kg_retriever_uses_the_checked_driver():
    source = (ROOT / "graphqna/retrieval/kg.py").read_text()
    created = source.index("self.kg_retriever = Text2CypherRetriever(")
    wrapped = source.index("self.kg_retriever.driver = CheckedDriver(self.kg_retriever.driver)")
    assert created < wrapped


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

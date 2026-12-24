import ast
import json
from pathlib import Path

import pytest

from graphqna.models.entity import Entity
from graphqna.sources import chunk_source, graph_source, plain

ROOT = Path(__file__).resolve().parents[2]


class Date:
    """Stands in for neo4j.time.Date, which json cannot encode."""

    def __str__(self):
        return "2026-12-24"


def _entity(**properties):
    return {"id": "4:a:1", "type": ["Feature"], "properties": properties}


def test_a_chunk_source_has_the_text_index_and_score():
    record = {"node": {"text": "Hello.", "index": 3}, "score": 0.5, "id": "4:a:9"}
    assert chunk_source(record) == {"text": "Hello.", "chunk_index": 3, "score": 0.5}


def test_a_graph_source_keeps_entities_and_links():
    link = {"source_id": "4:a:1", "relationship": "PART_OF", "target_id": "4:a:2"}
    source = graph_source(
        {
            "chunk_text": "Hello.",
            "chunk_index": 0,
            "score": 0.9,
            "entities": [_entity(name="Search")],
            "relationships": [link],
        }
    )
    assert source == {
        "chunk_text": "Hello.",
        "chunk_index": 0,
        "score": 0.9,
        "entities": [_entity(name="Search")],
        "relationships": [link],
    }


def test_a_chunk_without_entities_has_none():
    source = graph_source(
        {
            "chunk_text": "Hello.",
            "score": 0.9,
            "entities": [{"id": None, "type": None, "properties": None}],
            "relationships": [{"source_id": None, "relationship": None}],
        }
    )
    assert source["entities"] == []
    assert source["relationships"] == []


def test_property_values_can_be_sent_as_json():
    source = graph_source({"entities": [_entity(released=Date(), tags=("a", Date()))]})
    properties = json.loads(json.dumps(source))["entities"][0]["properties"]
    assert properties == {"released": "2026-12-24", "tags": ["a", "2026-12-24"]}
    assert plain({"n": 1, "ok": True, "none": None}) == {"n": 1, "ok": True, "none": None}


def test_an_entity_accepts_the_text_ids_neo4j_returns():
    entity = Entity(labels=["Feature"], properties={"name": "A"}, node_id="4:a:1")
    assert entity.node_id == "4:a:1"
    assert Entity(labels=["F"], properties={"name": "A"}, node_id=7).node_id == 7


@pytest.mark.parametrize("module", ["vector", "graph", "kg"])
def test_each_method_asks_for_its_sources(module):
    """GraphRAG.search leaves the sources out unless return_context is set."""
    tree = ast.parse((ROOT / f"graphqna/retrieval/{module}.py").read_text())
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    searches = [call for call in calls if ast.unparse(call.func) == "rag.search"]
    assert len(searches) == 1
    keywords = {word.arg: ast.unparse(word.value) for word in searches[0].keywords}
    assert keywords.get("return_context") == "True"
    formatters = [
        ast.unparse(word.value)
        for call in calls
        for word in call.keywords
        if word.arg == "result_formatter"
    ]
    assert formatters == ["self._format_record"]

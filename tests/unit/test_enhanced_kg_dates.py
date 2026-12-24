import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

from graphqna.models.response import QueryResponse

PATH = Path(__file__).resolve().parents[2] / "graphqna/retrieval/enhanced_kg.py"


class Neo4jDate:
    """Stands in for neo4j.time.DateTime, which pydantic cannot turn into JSON."""

    def __str__(self):
        return "2026-01-02T03:04:05Z"


def test_an_answer_with_dates_can_be_sent_as_json(monkeypatch):
    stubs = {
        "langchain_openai": {"ChatOpenAI": object},
        "graphqna.db": {"Neo4jDatabase": object},
        "graphqna.retrieval": {},
        "graphqna.retrieval.base": {"BaseRetriever": object},
    }
    for name, content in stubs.items():
        module = ModuleType(name)
        module.__dict__.update(content)
        monkeypatch.setitem(sys.modules, name, module)
    spec = importlib.util.spec_from_file_location("graphqna_enhanced_kg", PATH)
    enhanced_kg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(enhanced_kg)

    prompts = []

    def invoke(prompt):
        prompts.append(prompt)
        return SimpleNamespace(content="Created in January.")

    retriever = object.__new__(enhanced_kg.EnhancedKGRetriever)
    retriever.domain_name = "Kiln"
    retriever.domain_prompts = {}
    retriever.llm = SimpleNamespace(invoke=invoke)
    retriever._generate_cypher = lambda query: "MATCH (d:Document) RETURN d"
    retriever._execute_cypher = lambda cypher: [
        {"created": Neo4jDate(), "node": {"properties": {"updated": Neo4jDate()}, "id": "n1"}}
    ]

    response = retriever.answer_question("When was the guide created?")

    assert isinstance(response, QueryResponse)
    assert response.answer == "Created in January."
    assert "created: 2026-01-02T03:04:05Z" in prompts[0]
    sent = json.loads(response.model_dump_json())
    expected = [
        {
            "created": "2026-01-02T03:04:05Z",
            "node": {"properties": {"updated": "2026-01-02T03:04:05Z"}, "id": "n1"},
        }
    ]
    assert sent["context"]["raw_results"] == expected
    assert sent["metadata"]["results"] == expected
    assert sent["context"]["entities"][0]["properties"] == {"updated": "2026-01-02T03:04:05Z"}

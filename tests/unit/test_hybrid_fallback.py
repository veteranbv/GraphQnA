import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from graphqna.models.response import QueryResponse

PATH = Path(__file__).resolve().parents[2] / "graphqna/retrieval/hybrid_retriever.py"

NOT_APPLICABLE = "Not applicable: This information is not available."
TRANSLATED = "Das steht nicht in der Wissensbasis Kiln."
TEMPLATES = {"not_applicable": "Das steht nicht in der Wissensbasis {domain_name}."}
ERROR = "Error retrieving answer: Invalid input 'RETURN' (line 1, column 18)"


@pytest.fixture
def ask(monkeypatch):
    """Ask a relationship question: enhanced_kg answers first, kg is the fallback."""

    class BaseRetriever:
        def __init__(self, db=None, settings=None):
            self.db, self.settings = db, settings

    stubs = {
        "langchain_openai": {"ChatOpenAI": object},
        "graphqna.db": {"Neo4jDatabase": object},
        "graphqna.retrieval": {},
        "graphqna.retrieval.base": {"BaseRetriever": BaseRetriever},
        "graphqna.retrieval.vector": {"VectorRetriever": object},
        "graphqna.retrieval.graph": {"GraphRetriever": object},
        "graphqna.retrieval.kg": {"KnowledgeGraphRetriever": object},
        "graphqna.retrieval.enhanced_kg": {"EnhancedKGRetriever": object},
    }
    for name, content in stubs.items():
        module = ModuleType(name)
        module.__dict__.update(content)
        monkeypatch.setitem(sys.modules, name, module)
    spec = importlib.util.spec_from_file_location("graphqna_hybrid", PATH)
    hybrid = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hybrid)

    def retriever(answer):
        def answer_question(query, top_k=None):
            if isinstance(answer, Exception):
                raise answer
            error = {"error": "details"} if answer == ERROR else {}
            return QueryResponse(
                query=query, answer=answer, retrieval_method="kg", query_time=0.1, metadata=error
            )

        return SimpleNamespace(answer_question=answer_question)

    def run(primary, fallback):
        return hybrid.HybridRetriever(
            settings=SimpleNamespace(domain_name="Kiln", domain_prompts={}, response_templates=TEMPLATES),
            vector_retriever=retriever("unused"),
            graph_retriever=retriever("unused"),
            enhanced_kg_retriever=retriever(primary),
            kg_retriever=retriever(fallback),
            classifier=SimpleNamespace(classify=lambda query: hybrid.QueryType.RELATIONSHIP),
        ).answer_question("Which features need the kiln?")

    return run


@pytest.mark.parametrize(
    "primary, fallback, expected",
    [
        ("Glazing.", "Firing.", "Glazing."),
        (NOT_APPLICABLE, "Firing.", "Firing."),
        (ERROR, "Firing.", "Firing."),
        (RuntimeError("no connection"), "Firing.", "Firing."),
        (NOT_APPLICABLE, ERROR, NOT_APPLICABLE),
        (NOT_APPLICABLE, RuntimeError("no connection"), NOT_APPLICABLE),
        (ERROR, NOT_APPLICABLE, NOT_APPLICABLE),
        (TRANSLATED, "Firing.", "Firing."),
        (TRANSLATED, ERROR, TRANSLATED),
    ],
)
def test_the_best_answer_of_both_methods_is_used(ask, primary, fallback, expected):
    assert ask(primary, fallback).answer == expected


@pytest.mark.parametrize("fallback", [ERROR, RuntimeError("no connection")])
def test_two_errors_are_not_shown_to_the_user(ask, fallback):
    response = ask(ERROR, fallback)
    assert response.answer.startswith("I apologize, but I encountered an error")
    assert response.retrieval_method == "hybrid"
    assert response.metadata["error"] == "enhanced_kg and kg failed"

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

PATH = Path(__file__).resolve().parents[2] / "graphqna/retrieval/enhanced_kg.py"
CYPHER = "MATCH (f:Feature) RETURN f.name, f.description"


@pytest.fixture
def make(monkeypatch):
    """Load enhanced_kg.py without the Neo4j and OpenAI packages."""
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
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def make(rows, *answers):
        """The model gives these answers in turn. An exception is raised."""
        answers = list(answers)
        prompts = []

        def invoke(prompt):
            prompts.append(prompt)
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return SimpleNamespace(content=answer)

        retriever = object.__new__(module.EnhancedKGRetriever)
        retriever.domain_name = "Kiln"
        retriever.domain_prompts = {}
        retriever.settings = SimpleNamespace(fallback_queries={})
        retriever.node_labels = ["Feature"]
        retriever.relationship_types = ["REQUIRES"]
        retriever.llm = SimpleNamespace(invoke=invoke)
        retriever._execute_cypher = lambda cypher: rows
        return retriever, prompts

    return make


def _features(count, description="Hot"):
    return [{"f.name": f"Feature {i}", "f.description": description} for i in range(1, count + 1)]


def _shown(prompt):
    return [int(number) for number in re.findall(r"f\.name: Feature (\d+)\n", prompt)]


def test_a_list_question_gets_every_row(make):
    """The model saw 10 rows and answered "There are 10 features"."""
    retriever, prompts = make(_features(25), CYPHER, "There are 25 features.")
    response = retriever.answer_question("Which features are there?")
    assert _shown(prompts[1]) == list(range(1, 26))
    assert "only the first" not in prompts[1]
    assert response.answer == "There are 25 features."
    assert response.retrieval_method == "enhanced_kg"
    assert response.context.query == CYPHER


@pytest.mark.parametrize("length, shown", [(1000, 19), (5000, 10)])
def test_the_model_knows_when_rows_are_missing(make, length, shown):
    retriever, prompts = make(_features(40, "x" * length), CYPHER, "Many.")
    retriever.answer_question("Which features are there?")
    assert _shown(prompts[1]) == list(range(1, shown + 1))
    assert f"only the first {shown} of 40 results" in prompts[1]
    assert len(prompts[1]) < max(21_000, shown * length + 1500)


def test_a_failed_model_call_is_an_error_and_not_a_missing_fact(make):
    retriever, _ = make(_features(3), CYPHER, RuntimeError("quota exceeded"))
    response = retriever.answer_question("Which features are there?")
    assert response.answer == "Error retrieving answer: quota exceeded"
    assert response.metadata == {"error": "quota exceeded"}
    assert response.retrieval_method == "enhanced_kg"
    assert response.context.query == CYPHER


@pytest.mark.parametrize("rows, error", [([], "quota exceeded"), (_features(2), None)])
def test_without_a_query_from_the_model_the_keywords_are_tried(make, rows, error):
    retriever, prompts = make(rows, RuntimeError("quota exceeded"), "Two.")
    assert retriever.retrieve("Which glaze?") == rows
    retriever, prompts = make(rows, RuntimeError("quota exceeded"), "Two.")
    response = retriever.answer_question("Which glaze?")
    assert response.metadata.get("error") == error
    assert response.answer == (f"Error retrieving answer: {error}" if error else "Two.")
    assert "CONTAINS 'glaze'" in response.context.query


@pytest.mark.parametrize("cypher", [CYPHER, "UNKNOWN"])
def test_nothing_found_is_no_error(make, cypher):
    retriever, prompts = make([], cypher)
    response = retriever.answer_question("Which features are there?")
    assert response.answer.startswith("Not applicable: This information is not available in the Kiln")
    assert "error" not in response.metadata
    assert response.retrieval_method == "enhanced_kg"
    assert len(prompts) == 1


@pytest.mark.parametrize(
    "column, label",
    [("f.name", "Entity"), ("name", "Entity"), ("feature_name", "Feature"), ("rolename", "Role")],
)
def test_a_source_has_no_variable_as_its_label(make, column, label):
    retriever, _ = make([{column: "Accounts"}], CYPHER, "Accounts.")
    [entity] = retriever.answer_question("Which features are there?").context.entities
    assert (entity.labels, entity.properties) == ([label], {"name": "Accounts"})

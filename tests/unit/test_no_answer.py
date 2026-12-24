import argparse
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from graphqna.messages import is_not_applicable
from graphqna.models.response import QueryResponse

PACKAGE = Path(__file__).resolve().parents[2] / "graphqna"
METHODS = ["vector", "graphrag", "kg", "enhanced_kg", "hybrid"]
SETTINGS = SimpleNamespace(
    domain_name="Kiln",
    response_templates={"not_applicable": "Das steht nicht in der Wissensbasis {domain_name}."},
    domain_prompts={"not_applicable": "Keine Angabe zu {domain_name}. Bitte nachlesen."},
    chunking=SimpleNamespace(vector_top_k=5),
    neo4j=SimpleNamespace(database="kiln"),
)
ANSWERS = {
    "short": ("Yes.", {}),
    "error in the text": ("The error E1 means that the kiln is too hot for this glaze.", {}),
    "nothing": ("Das steht nicht in der Wissensbasis Kiln.", {"not_applicable": True}),
    "down": ("Error: no connection to the database, please try again later", {"error": "no connection"}),
}


@pytest.mark.parametrize(
    "answer, expected",
    [
        ("Not applicable: This information is not available.", True),
        ('"Not applicable: nothing."', True),
        ("Das steht nicht in der Wissensbasis Kiln.", True),
        ("*das steht nicht in der\nWissensbasis Kiln.* Bitte nachlesen.", True),
        ("Keine Angabe zu Kiln. Bitte nachlesen.", True),
        ("Das steht nicht in der Wissensbasis Ofen.", False),
        ("Der Satz lautet: Das steht nicht in der Wissensbasis Kiln.", False),
        ("At 90 degrees.", False),
        ("", False),
    ],
)
def test_an_answer_without_information_is_found_in_any_language(answer, expected):
    assert is_not_applicable(answer, SETTINGS) is expected


@pytest.mark.parametrize("texts", [{}, {"not_applicable": ""}])
def test_without_a_configured_text_only_the_default_counts(texts):
    settings = SimpleNamespace(domain_name="Kiln", response_templates=texts, domain_prompts=texts)
    assert is_not_applicable("Not applicable: nothing.", settings)
    assert not is_not_applicable("At 90 degrees.", settings)


def _load(monkeypatch, name, stubs):
    for module_name, content in stubs.items():
        module = ModuleType(module_name)
        module.__dict__.update(content)
        monkeypatch.setitem(sys.modules, module_name, module)
    spec = importlib.util.spec_from_file_location(f"graphqna_{name.replace('/', '_')}", PACKAGE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _response(question, method="vector"):
    answer, metadata = ANSWERS[question]
    return QueryResponse(query=question, answer=answer, retrieval_method=method, query_time=0.1, metadata=metadata)


@pytest.mark.parametrize("answer, metadata", [ANSWERS["nothing"], ANSWERS["short"]])
def test_the_response_says_that_there_was_no_information(monkeypatch, answer, metadata):
    names = {"vector": "Vector", "graph": "Graph", "kg": "KnowledgeGraph", "enhanced_kg": "EnhancedKG", "hybrid_retriever": "Hybrid"}
    stubs = {f"graphqna.retrieval.{name}": {f"{start}Retriever": object} for name, start in names.items()}
    stubs.update({"graphqna.retrieval": {}, "graphqna.retrieval.base": {"BaseRetriever": object}, "graphqna.db": {"Neo4jDatabase": object}})
    service = _load(monkeypatch, "retrieval/service", stubs).RetrievalService(db=object(), settings=SETTINGS)
    response = QueryResponse(query="?", answer=answer, retrieval_method="vector", query_time=0.1)
    service.get_retriever = lambda method: SimpleNamespace(answer_question=lambda **kwargs: response)
    assert service.answer_question("?").metadata == metadata


@pytest.fixture
def run(monkeypatch):
    """Run a command with a service that knows the answers above."""
    asked = []

    class Service:
        def answer_question(self, query, method, top_k=None):
            asked.append((query, method))
            return _response(query, method)

        def close(self):
            asked.append("closed")

    stubs = {
        "graphqna.retrieval": {
            "RetrievalService": Service,
            "RetrievalMethod": [SimpleNamespace(value=method) for method in METHODS],
        }
    }

    def run(name, *options):
        command = _load(monkeypatch, f"cli/commands/{name}", stubs)
        monkeypatch.setattr(command, "get_settings", lambda: SETTINGS)
        parser = argparse.ArgumentParser()
        command.configure_parser(parser)
        return command.execute(parser.parse_args([str(option) for option in options])), asked

    return run


@pytest.mark.parametrize(
    "questions, code, errors",
    [
        (["short", "error in the text"], 0, [None, None]),
        (["short", "nothing"], 1, [None, "The knowledge base has no information about this"]),
        (["down"], 1, ["no connection"]),
    ],
)
def test_a_test_passes_with_an_answer(run, tmp_path, questions, code, errors):
    (tmp_path / "questions.txt").write_text("\n".join(questions))
    options = ("--suite", "custom", "--file", tmp_path / "questions.txt", "--output", tmp_path / "out.json")
    assert run("test", *options)[0] == code
    results = json.loads((tmp_path / "out.json").read_text())
    shown = [question["results"]["graphrag"] for question in results["questions"]]
    assert [result.get("error") for result in shown] == errors
    assert [result["success"] for result in shown] == [error is None for error in errors]
    assert results["successful"] == errors.count(None)


def test_all_means_all_methods(run, tmp_path):
    (tmp_path / "questions.txt").write_text("short")
    code, asked = run("test", "--suite", "custom", "--file", tmp_path / "questions.txt", "--method", "all")
    assert code == 0
    assert asked == [*(("short", method) for method in METHODS), "closed"]


@pytest.mark.parametrize("question, code", [("short", 0), ("nothing", 0), ("down", 1)])
def test_the_query_command_fails_on_an_error(run, tmp_path, question, code):
    assert run("query", question)[0] == code
    assert run("query", question, "--output", tmp_path / "one.json")[0] == code

    (tmp_path / "questions.txt").write_text(f"{question}\nshort")
    assert run("query", "--file", tmp_path / "questions.txt", "--output", tmp_path / "out.json")[0] == code
    first, second = json.loads((tmp_path / "out.json").read_text())
    assert first.get("error") == ("no connection" if code else None)
    assert "error" not in second

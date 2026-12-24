import argparse
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

COMMANDS = Path(__file__).resolve().parents[2] / "graphqna/cli/commands"


class FakePipeline:
    """Notes what happens to the database."""

    events = []

    def __init__(self):
        self.db = SimpleNamespace(
            clear_database=lambda: self.events.append("cleared"), get_database_stats=lambda: {}
        )
        self.vector_index = SimpleNamespace(
            get_index_stats=lambda: {}, check_settings=lambda: None
        )

    async def ingest_document(self, file_path, clear_database, advanced_kg):
        self.events.append(file_path.name)
        return {"status": "error" if file_path.stem == "refused" else "success"}


@pytest.fixture
def rebuild(monkeypatch, tmp_path):
    """Run `test --rebuild` with the real ingest command, without the Neo4j and OpenAI packages."""
    stubs = {
        "graphqna.ingest": {"IngestionPipeline": FakePipeline},
        "graphqna.retrieval": {"RetrievalService": object, "RetrievalMethod": []},
        "graphqna.cli.commands": {},
    }
    for name, content in stubs.items():
        module = ModuleType(name)
        module.__dict__.update(content)
        monkeypatch.setitem(sys.modules, name, module)
    commands = {}
    for name in ("ingest", "test"):
        spec = importlib.util.spec_from_file_location(f"graphqna_{name}_command", COMMANDS / f"{name}.py")
        commands[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(commands[name])
        monkeypatch.setattr(commands[name], "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    sys.modules["graphqna.cli.commands"].ingest = commands["ingest"]
    command = commands["test"]
    events = []
    monkeypatch.setattr(FakePipeline, "events", events)
    monkeypatch.setattr(command, "load_basic_tests", lambda: [{"question": "?"}])
    monkeypatch.setattr(command, "run_tests", lambda **kwargs: events.append("questions") or {"successful": 1, "total": 1})
    monkeypatch.setattr(command, "show_results", lambda *args, **kwargs: None)
    (tmp_path / "raw").mkdir()

    def run(*options, files=("a.md", "b.md", "c.txt"), answer=None):
        def reply(prompt):
            if answer is None:
                raise EOFError
            return answer

        monkeypatch.setattr("builtins.input", reply)
        for name in files:
            (tmp_path / "raw" / name).write_text("text")
        parser = argparse.ArgumentParser()
        command.configure_parser(parser)
        code = command.execute(parser.parse_args(list(options)))
        return code, events

    return run


@pytest.mark.parametrize("answer", ["", "n", "no", None])
def test_rebuild_does_nothing_without_a_yes(rebuild, answer, capsys):
    assert rebuild("--rebuild", answer=answer) == (1, [])
    assert "delete ALL data" in capsys.readouterr().out


@pytest.mark.parametrize("options, answer", [(["--rebuild"], "Y"), (["--rebuild", "--force"], None)])
def test_rebuild_replaces_the_database_with_all_files(rebuild, options, answer):
    code, [first, *files, last] = rebuild(*options, answer=answer)
    assert (code, first, last) == (0, "cleared", "questions")
    assert sorted(files) == ["a.md", "b.md"]


def test_rebuild_without_files_keeps_the_database(rebuild):
    assert rebuild("--rebuild", "--force", files=["c.txt"]) == (1, [])


def test_no_questions_after_a_failed_rebuild(rebuild):
    assert rebuild("--rebuild", "--force", files=["refused.md"]) == (1, ["cleared", "refused.md"])


def test_no_rebuild_unless_asked_for(rebuild):
    assert rebuild("--force") == (0, ["questions"])

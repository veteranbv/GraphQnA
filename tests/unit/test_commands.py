import argparse
import ast
import builtins
import dis
import importlib.util
import logging
import subprocess
import sys
from pathlib import Path
from types import CodeType, ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = sorted((ROOT / "scripts").glob("*.py"))


def _load(name):
    spec = importlib.util.spec_from_file_location("graphqna_module", ROOT / f"graphqna/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _code(code):
    yield code
    for constant in code.co_consts:
        if isinstance(constant, CodeType):
            yield from _code(constant)


@pytest.mark.parametrize(
    "path", [*SCRIPTS, *sorted((ROOT / "graphqna").rglob("*.py"))], ids=lambda path: str(path.relative_to(ROOT))
)
def test_every_name_is_defined(path):
    """The demo script used get_settings without an import, and failed when somebody chose option 1."""
    steps = [step for code in _code(compile(path.read_text(encoding="utf-8"), path, "exec")) for step in dis.get_instructions(code)]
    known = {step.argval for step in steps if step.opname in ("STORE_NAME", "STORE_GLOBAL")}
    known |= {*dir(builtins), "__file__", "__annotations__"}
    used = {step.argval for step in steps if step.opname in ("LOAD_GLOBAL", "LOAD_NAME")}
    assert used - known == set()


@pytest.mark.parametrize("path", [path for path in SCRIPTS if path.name != "__init__.py"], ids=lambda path: path.name)
def test_the_scripts_find_the_package(path, tmp_path):
    """Python puts the folder of the script on its path, not the one above it."""
    code = f"""
import importlib.util, runpy
try:
    runpy.run_path({str(path)!r}, run_name="only_imports")
except Exception:
    pass  # The other packages may be missing here
print("graphqna", "found" if importlib.util.find_spec("graphqna") else "missing")
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", code], cwd=tmp_path, capture_output=True, text=True)
    assert result.stdout.splitlines()[-1:] == ["graphqna found"], result.stderr


def test_the_log_level_can_be_lowercase(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "debug")
    level = _load("config/settings").Settings.model_fields["log_level"].default
    assert getattr(logging, level) == logging.DEBUG


@pytest.fixture
def main(monkeypatch, tmp_path):
    """The command line, with commands that only write down their options."""

    def command(option):
        return SimpleNamespace(
            configure_parser=lambda parser: parser.add_argument(option),
            execute=lambda args: ran.append(args) or 0,
        )

    ran = []
    commands = ModuleType("graphqna.cli.commands")
    commands.__dict__.update(
        db=command("--backup"), ingest=command("--file"), query=command("--output"), test=command("--output")
    )
    monkeypatch.setitem(sys.modules, "graphqna.cli.commands", commands)
    settings = SimpleNamespace(logs_dir=tmp_path / "logs", log_level="INFO")
    monkeypatch.setattr("graphqna.config.get_settings", lambda: settings)
    return SimpleNamespace(run=_load("cli/main").main, ran=ran)


@pytest.mark.parametrize("command", [["db", "--backup"], ["query", "--output"], ["test", "--output"]])
def test_the_folder_for_the_results_is_made_first(main, tmp_path, command):
    """`test --output output/results.json` asked all questions and then failed, because output/ was missing."""
    folder = tmp_path / "output/today"
    assert main.run([*command, str(folder / "results.json")]) == 0
    assert folder.is_dir() and list(folder.iterdir()) == [] and len(main.ran) == 1
    assert main.run([*command, str(folder / "results.json")]) == 0


def test_no_question_is_asked_when_the_folder_cannot_be_made(main, tmp_path, capsys):
    (tmp_path / "file").write_text("")
    with pytest.raises(SystemExit):
        main.run(["test", "--output", str(tmp_path / "file/results.json")])
    assert main.ran == []
    assert "cannot write to" in capsys.readouterr().err


def test_a_command_without_a_file_makes_no_folder(main, tmp_path):
    assert main.run(["query"]) == main.run(["ingest", "--file", str(tmp_path / "no/a.md")]) == 0
    assert [path.name for path in tmp_path.iterdir()] == ["logs"]


@pytest.mark.parametrize("option", ["--stats", "--check-index"])
@pytest.mark.parametrize("error", [None, "Connection refused"])
def test_a_database_that_does_not_answer_is_not_an_empty_one(monkeypatch, capsys, option, error):
    stats = {"total_nodes": 0, "total_relationships": 0, "index_name": "document-chunks"}
    stats.update({"error": error} if error else {})
    package = ModuleType("graphqna.db")
    package.Neo4jDatabase = lambda: SimpleNamespace(
        get_database_stats=lambda: stats, get_indexes=lambda: [], close=lambda: None
    )
    package.VectorIndex = lambda db: SimpleNamespace(get_index_stats=lambda: stats)
    monkeypatch.setitem(sys.modules, "graphqna.db", package)
    command = _load("cli/commands/db")
    parser = argparse.ArgumentParser()
    command.configure_parser(parser)
    assert command.execute(parser.parse_args([option])) == (1 if error else 0)
    output = capsys.readouterr().out
    assert ("Failed to read the database: Connection refused" in output) == bool(error)
    assert ("Nodes" in output) != bool(error)


def test_the_info_endpoint_lists_the_configured_types():
    tree = ast.parse((ROOT / "graphqna/api/server.py").read_text(encoding="utf-8"))
    [function] = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "get_info"]
    function.decorator_list, function.args.defaults = [], []
    for argument in function.args.args:
        argument.annotation = None
    names = {"RetrievalMethod": [], "InfoResponse": dict, "logger": logging.getLogger("test")}
    exec(compile(ast.Module([function], []), "server.py", "exec"), names)
    settings = SimpleNamespace(
        domain_name="Kiln", entity_definitions=[{"label": "Glaze"}], relation_definitions=[{"label": "MELTS_AT"}]
    )
    info = names["get_info"](SimpleNamespace(query=lambda query: []), settings)
    assert info["domain_config"] == {"name": "Kiln", "entity_types": ["Glaze"], "relationship_types": ["MELTS_AT"]}

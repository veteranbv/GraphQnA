import argparse
import asyncio
import contextlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from graphqna.models.document import Document

ROOT = Path(__file__).resolve().parents[2]


class FakePipeline:
    """Notes the event loop and the copied files each time a file comes in."""

    processed_dir: Path
    fail = ()

    def __init__(self):
        self.seen = []
        FakePipeline.last = self
        self.db = SimpleNamespace(get_database_stats=lambda: {})
        self.vector_index = SimpleNamespace(
            get_index_stats=lambda: {}, check_settings=lambda: None
        )
        self.versions = SimpleNamespace(is_stored=lambda document: _version(document) in self.stored)

    async def ingest_document(self, file_path, clear_database, advanced_kg):
        copied = {f.name for f in self.processed_dir.glob("*")}
        self.seen.append((file_path.name, asyncio.get_running_loop(), copied))
        if file_path.name in self.fail:
            return {"status": "error"}
        with contextlib.suppress(OSError, ValueError):
            self.stored.add(_version(Document.from_file(file_path)))
        return {"status": "success"}


def _version(document):
    return document.metadata.source, document.text


@pytest.fixture
def ingest(monkeypatch, tmp_path):
    """Load the command without the Neo4j and OpenAI packages."""
    package = ModuleType("graphqna.ingest")
    package.IngestionPipeline = FakePipeline
    monkeypatch.setitem(sys.modules, "graphqna.ingest", package)
    monkeypatch.setattr(FakePipeline, "processed_dir", tmp_path / "processed", raising=False)
    monkeypatch.setattr(FakePipeline, "stored", set(), raising=False)
    spec = importlib.util.spec_from_file_location(
        "graphqna_ingest_command", ROOT / "graphqna/cli/commands/ingest.py"
    )
    command = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(command)
    monkeypatch.setattr(command, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    docs = tmp_path / "raw"
    docs.mkdir()
    for number in range(5):
        (docs / f"{number}.md").write_text("text")

    def run(*options):
        parser = argparse.ArgumentParser()
        command.configure_parser(parser)
        return command.execute(
            parser.parse_args(["--directory", str(docs), "--batch-size", "2", *options])
        )

    return run


def test_all_batches_share_one_event_loop(ingest):
    """Each batch had its own loop, and the kept connections of the model
    client failed in the next one with "Event loop is closed".
    """
    assert ingest() == 0
    seen = FakePipeline.last.seen
    assert len(seen) == 5
    assert len({id(loop) for _, loop, _ in seen}) == 1


def test_the_files_of_a_batch_are_copied_before_the_next_one_starts(ingest):
    assert ingest("--move-processed") == 0
    seen = FakePipeline.last.seen
    names = [name for name, _, _ in seen]
    assert [copied for _, _, copied in seen] == [
        set(),
        set(),
        set(names[:2]),
        set(names[:2]),
        set(names[:4]),
    ]


def test_a_file_that_fails_is_counted_and_not_copied(ingest, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(FakePipeline, "fail", ("3.md",))
    assert ingest("--move-processed") == 1
    assert "Successfully processed: 4\nErrors: 1\n" in capsys.readouterr().out
    copied = {f.name for f in (tmp_path / "processed").glob("*")}
    assert copied == {"0.md", "1.md", "2.md", "4.md"}


@pytest.fixture
def cleared(monkeypatch):
    """The names of the files that were ingested before each clear."""
    calls = []
    new = FakePipeline.__init__

    def init(self):
        new(self)
        self.db.clear_database = lambda: calls.append([name for name, _, _ in self.seen])

    monkeypatch.setattr(FakePipeline, "__init__", init)
    return calls


@pytest.mark.parametrize(
    "name, content, reason",
    [("9.pdf", b"%PDF", "PDF"), ("9.md", b"\xff", "read"), ("9.md", b" ", "empty")],
)
def test_clear_keeps_the_database_when_a_file_cannot_be_read(
    ingest, cleared, tmp_path, capsys, name, content, reason
):
    (tmp_path / "raw" / name).write_bytes(content)
    (tmp_path / "raw" / "8.docx").write_bytes(b"PK")
    assert ingest("--clear", "--pattern", "*") == 1
    assert cleared == []
    output = capsys.readouterr().out
    assert f"❌ {name}: " in output and reason in output
    assert "2 of 7 files cannot be read. The database was not cleared." in output
    assert ingest("--pattern", "*") == 0, "only --clear needs all files"


def test_clear_runs_once_before_the_first_file(ingest, cleared):
    assert ingest("--clear") == 0
    assert cleared == [[]]
    assert len(FakePipeline.last.seen) == 5


def test_a_cleared_database_gets_the_processed_files_again(ingest, cleared):
    assert ingest("--move-processed") == 0
    FakePipeline.last = None
    assert ingest("--clear", "--skip-existing") == 0
    assert len(FakePipeline.last.seen) == 5


def _names():
    return sorted(name for name, _, _ in FakePipeline.last.seen)


def test_only_unchanged_files_are_skipped(ingest, monkeypatch, tmp_path, capsys):
    """The command compared file names with the processed folder, without the extension."""
    processed = tmp_path / "processed"
    processed.mkdir()
    (processed / "0.txt").write_text("another file")
    monkeypatch.setattr(FakePipeline, "fail", ("3.md",))
    assert ingest("--skip-existing") == 1
    assert _names() == ["0.md", "1.md", "2.md", "3.md", "4.md"]

    monkeypatch.setattr(FakePipeline, "fail", ())
    (tmp_path / "raw" / "1.md").write_text("new text")
    (tmp_path / "raw" / "5.md").write_text("text")
    assert ingest("--skip-existing") == 0
    assert _names() == ["1.md", "3.md", "5.md"], "changed, failed and new files"

    capsys.readouterr()
    assert ingest("--skip-existing") == 0
    assert _names() == []
    assert capsys.readouterr().out == "All files have already been processed\n"
    assert ingest() == 0
    assert len(_names()) == 6


def test_an_unreadable_file_is_not_skipped(ingest, tmp_path):
    (tmp_path / "raw" / "6.md").write_bytes(b"\xff")
    ingest("--skip-existing")
    assert "6.md" in _names()


def test_a_file_that_is_named_twice_is_ingested_once(ingest, tmp_path):
    assert ingest("--file", str(tmp_path / "raw" / "0.md")) == 0
    assert _names() == ["0.md", "1.md", "2.md", "3.md", "4.md"]


def test_skip_existing_without_a_database_is_an_error(ingest, monkeypatch, capsys):
    new = FakePipeline.__init__

    def init(self):
        def is_stored(document):
            raise ConnectionError("no connection")

        new(self)
        self.versions.is_stored = is_stored

    monkeypatch.setattr(FakePipeline, "__init__", init)
    assert ingest("--skip-existing") == 1
    assert capsys.readouterr().out == "Error: no connection\n"
    assert _names() == []


@pytest.mark.parametrize("options", [[], ["--clear"], ["--skip-existing"]])
def test_an_index_with_other_settings_stops_the_run_before_anything_else(
    ingest, cleared, monkeypatch, capsys, options
):
    new = FakePipeline.__init__

    def init(self):
        def check():
            raise ValueError("The vector index has 1536 dimensions")

        new(self)
        self.vector_index.check_settings = check

    monkeypatch.setattr(FakePipeline, "__init__", init)
    assert ingest(*options) == 1
    assert capsys.readouterr().out == "Error: The vector index has 1536 dimensions\n"
    assert _names() == cleared == []

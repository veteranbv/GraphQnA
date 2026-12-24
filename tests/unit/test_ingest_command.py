import argparse
import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


class FakePipeline:
    """Notes the event loop and the copied files each time a file comes in."""

    processed_dir: Path
    fail = ()

    def __init__(self):
        self.seen = []
        FakePipeline.last = self
        self.db = SimpleNamespace(get_database_stats=lambda: {})
        self.vector_index = SimpleNamespace(get_index_stats=lambda: {})

    async def ingest_document(self, file_path, clear_database, advanced_kg):
        copied = {f.name for f in self.processed_dir.glob("*")}
        self.seen.append((file_path.name, asyncio.get_running_loop(), copied))
        return {"status": "error" if file_path.name in self.fail else "success"}


@pytest.fixture
def ingest(monkeypatch, tmp_path):
    """Load the command without the Neo4j and OpenAI packages."""
    package = ModuleType("graphqna.ingest")
    package.IngestionPipeline = FakePipeline
    monkeypatch.setitem(sys.modules, "graphqna.ingest", package)
    monkeypatch.setattr(FakePipeline, "processed_dir", tmp_path / "processed", raising=False)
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
    """A run that is stopped half way must not repeat them with --skip-existing."""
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

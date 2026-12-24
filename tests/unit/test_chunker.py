import importlib.util
import random
from pathlib import Path
from types import SimpleNamespace

import pytest

# graphqna.ingest imports the Neo4j and OpenAI packages, which these tests do
# not need, so load the one file.
_PATH = Path(__file__).resolve().parents[2] / "graphqna/ingest/chunker.py"
_SPEC = importlib.util.spec_from_file_location("graphqna_chunker", _PATH)
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
DocumentChunker = _MODULE.DocumentChunker


@pytest.fixture(autouse=True)
def stop_an_endless_loop(monkeypatch):
    """Fail when the chunker stops moving forward, before it fills the memory."""
    find, calls = _MODULE._find_split_point, []

    def counted(*args):
        calls.append(None)
        assert len(calls) < 20_000, "the chunker does not move forward"
        return find(*args)

    monkeypatch.setattr(_MODULE, "_find_split_point", counted)


def _chunk(text, size=1000, overlap=200):
    chunking = SimpleNamespace(chunk_size=size, chunk_overlap=overlap)
    return DocumentChunker(settings=SimpleNamespace(chunking=chunking))._create_chunks(
        text
    )


def _assert_whole_document_is_covered(text, chunks):
    covered = set()
    for chunk in chunks:
        assert text[chunk.start_char : chunk.end_char] == chunk.text
        covered.update(range(chunk.start_char, chunk.end_char))
    lost = [i for i, char in enumerate(text) if i not in covered and not char.isspace()]
    assert not lost, f"characters {lost[:5]} are in no chunk"


def test_text_before_the_first_heading_is_kept():
    text = "Release 4.2 ships on Friday.\n\n# Setup\n\nInstall it.\n"
    chunks = _chunk(text)
    assert "Release 4.2 ships on Friday." in chunks[0].text
    _assert_whole_document_is_covered(text, chunks)


def test_offsets_are_right_when_the_document_starts_with_blank_lines():
    text = "\n\n\n# Setup\n\nInstall it.\n"
    chunks = _chunk(text)
    assert chunks[0].start_char == 3
    _assert_whole_document_is_covered(text, chunks)


def test_a_blank_chunk_does_not_fail_the_document():
    text = "# A\n\nFirst.\n" + "\n" * 300 + "# B\n\nLast.\n"
    chunks = _chunk(text, size=50, overlap=5)
    assert all(chunk.text.strip() for chunk in chunks)
    assert [chunk.index for chunk in chunks] == list(range(len(chunks)))
    _assert_whole_document_is_covered(text, chunks)


@pytest.mark.parametrize("overlap", [0, 20, 50, 70, 99])
def test_random_documents_are_covered_for_any_allowed_overlap(overlap):
    rnd = random.Random(overlap)
    pieces = ["# H\n", "\n", "\n\n", "word " * 20, "A sentence. " * 6, "x" * 130]
    for _ in range(200):
        text = "Intro. " + "".join(rnd.choices(pieces, k=rnd.randint(1, 8)))
        chunks = _chunk(text, size=100, overlap=overlap)
        assert all(len(chunk.text) <= 100 for chunk in chunks)
        _assert_whole_document_is_covered(text, chunks)


@pytest.mark.parametrize("overlap", [-1, 100, 150])
def test_an_overlap_that_cannot_work_is_rejected(overlap):
    with pytest.raises(ValueError, match="CHUNK_OVERLAP"):
        _chunk("text", size=100, overlap=overlap)

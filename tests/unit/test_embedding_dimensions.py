from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "graphqna"


def test_no_silent_embedding_truncation():
    hits = []
    for path in PACKAGE.rglob("*.py"):
        text = path.read_text()
        for needle in (
            "Truncating embedding",
            "Padding embedding",
            "embedding[:expected_dimensions]",
            "query_vector[:self.index_dimensions]",
        ):
            if needle in text:
                hits.append(f"{path.relative_to(ROOT)} contains {needle!r}")
    assert not hits, (
        "Do not truncate or pad embeddings. Call "
        "graphqna.embeddings.require_dimensions and set "
        "EMBEDDING_DIMENSIONS to the model output "
        "(3072 for text-embedding-3-large).\n" + "\n".join(hits)
    )


def test_default_dimensions_match_text_embedding_3_large(monkeypatch):
    monkeypatch.delenv("EMBEDDING_DIMENSIONS", raising=False)
    monkeypatch.setenv("NEO4J_URI", "bolt://localhost:7687")
    monkeypatch.setenv("NEO4J_USERNAME", "neo4j")
    monkeypatch.setenv("NEO4J_PASSWORD", "password")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    from graphqna.config.settings import Settings

    settings = Settings()
    assert settings.llm.embedding_model == "text-embedding-3-large"
    assert settings.vector.dimensions == 3072, (
        "Default EMBEDDING_DIMENSIONS must be 3072 for "
        "text-embedding-3-large. The 1536 fallback in "
        "graphqna/config/settings.py disagreed with .env.example."
    )


def test_require_dimensions_rejects_the_1536_slice():
    from graphqna.embeddings import EmbeddingDimensionError, require_dimensions

    vector = [0.1] * 3072
    with pytest.raises(EmbeddingDimensionError, match="Do not truncate or pad"):
        require_dimensions(vector, 1536)
    assert len(vector) == 3072


def test_require_dimensions_returns_a_matching_vector():
    from graphqna.embeddings import require_dimensions

    vector = [0.1] * 3072
    assert require_dimensions(vector, 3072) is vector

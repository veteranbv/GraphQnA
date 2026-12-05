from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "graphqna"


def test_label_formatting_lives_in_one_function():
    builder = (PACKAGE / "ingest/kg_builder.py").read_text()
    importer = (PACKAGE / "ingest/kg_importer.py").read_text()
    leftovers = []
    for name, text in (("kg_builder.py", builder), ("kg_importer.py", importer)):
        for needle in (
            "def _format_node_label",
            "def _format_node_type",
            "def _format_rel_type",
        ):
            if needle in text:
                leftovers.append(f"{name} still has {needle}")
        if "neo4j_label" not in text or "neo4j_rel_type" not in text:
            leftovers.append(f"{name} must call neo4j_label and neo4j_rel_type")
    assert not leftovers, (
        "Commit 0d85cce formatted Neo4j names twice, and the copies disagreed. "
        "Use graphqna.labels.neo4j_label and neo4j_rel_type.\n"
        + "\n".join(leftovers)
    )


def test_label_copies_disagreed_on_feature_and_whitespace():
    from graphqna.labels import neo4j_label, neo4j_rel_type

    assert neo4j_label("feature") == "Feature"
    assert neo4j_label("Technical Sales Process") == "TechnicalSalesProcess"
    assert neo4j_rel_type("Has  Access") == "HAS_ACCESS"
    assert neo4j_rel_type("Has Access Method") == "HAS_ACCESS_METHOD"


def test_raw_text_cannot_be_interpolated_into_cypher():
    from graphqna.labels import InvalidNeo4jIdentifier, neo4j_label, neo4j_rel_type

    injected = "Person`}) DETACH DELETE (n"
    with pytest.raises(InvalidNeo4jIdentifier):
        neo4j_label(injected)
    with pytest.raises(InvalidNeo4jIdentifier):
        neo4j_rel_type("RELATES_TO}) DETACH DELETE (n")
    with pytest.raises(InvalidNeo4jIdentifier):
        neo4j_label("")

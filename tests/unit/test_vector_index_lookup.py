import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("module", ["vector", "graph"])
def test_the_index_lookup_compares_with_list_columns(module):
    """labelsOrTypes and properties are lists, and CONTAINS on a list is null.

    With CONTAINS the lookup never found an index, so an index whose name was
    not VECTOR_INDEX_NAME failed with "No index with name ... found".
    """
    tree = ast.parse((ROOT / f"graphqna/retrieval/{module}.py").read_text())
    queries = [
        " ".join(node.value.split())
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "SHOW VECTOR INDEXES" in node.value
    ]
    assert len(queries) == 1
    query = queries[0]
    assert "WHERE $label IN labelsOrTypes AND $property IN properties" in query
    assert "CONTAINS" not in query
    # The configured index comes first when several cover the same property.
    assert query.endswith("ORDER BY name = $index_name DESC, name")

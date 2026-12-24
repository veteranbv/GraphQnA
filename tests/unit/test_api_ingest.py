import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_the_ingest_endpoint_does_not_claim_a_success():
    """It answered "Document successfully processed" and stored nothing.

    Replace this test when the endpoint ingests documents.
    """
    tree = ast.parse((ROOT / "graphqna/api/server.py").read_text())
    endpoint = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "ingest_document"
    )
    statements = endpoint.body[1:]  # after the docstring
    assert len(statements) == 1
    assert isinstance(statements[0], ast.Raise)
    assert "status_code=501" in ast.unparse(statements[0])

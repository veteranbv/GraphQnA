import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TREE = ast.parse((ROOT / "graphqna/api/server.py").read_text())


def _is_endpoint(node):
    return any(
        ast.unparse(decorator).startswith(("app.get(", "app.post("))
        for decorator in node.decorator_list
    )


def test_blocking_endpoints_do_not_run_on_the_event_loop():
    """FastAPI runs a def endpoint in its own thread. An async def endpoint that
    waits for the model holds up every other request, health checks included."""
    functions = [
        node
        for node in ast.walk(TREE)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    endpoints = [node for node in functions if _is_endpoint(node)]
    assert len(endpoints) >= 4
    assert [
        node.name for node in endpoints if isinstance(node, ast.AsyncFunctionDef)
    ] == []


def test_only_the_shutdown_closes_the_shared_connection():
    """Neo4jDatabase is one object for all requests. A request that closed it
    broke the others that were still running."""
    closers = [
        node.name
        for node in ast.walk(TREE)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(
            isinstance(call, ast.Call) and ast.unparse(call.func).endswith(".close")
            for call in ast.walk(node)
        )
    ]
    assert closers == ["lifespan"]

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

MODULE_TO_DIST = {
    "dotenv": "python-dotenv",
    "fastapi": "fastapi",
    "langchain_core": "langchain-core",
    "langchain_openai": "langchain-openai",
    "neo4j": "neo4j",
    "neo4j_graphrag": "neo4j-graphrag",
    "pydantic": "pydantic",
    "requests": "requests",
    "slack_bolt": "slack-bolt",
    "uvicorn": "uvicorn",
}


def _imported_top_levels():
    found = set()
    for path in (ROOT / "graphqna").rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    found.add(alias.name.split(".")[0])
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.level == 0
            ):
                found.add(node.module.split(".")[0])
    return found


def _dependency_tokens(text):
    return {
        token.lower()
        for token in re.findall(
            r"[A-Za-z0-9][A-Za-z0-9_.-]*(?:\[[A-Za-z0-9_,-]+\])?", text
        )
    }


def _has_dist(tokens, dist):
    return any(token == dist or token.startswith(dist + "[") for token in tokens)


def test_imported_distributions_are_in_both_manifests():
    pyproject = _dependency_tokens((ROOT / "pyproject.toml").read_text())
    requirements = _dependency_tokens((ROOT / "requirements.txt").read_text())
    problems = []
    for module in sorted(_imported_top_levels()):
        if module == "graphqna" or module in sys.stdlib_module_names:
            continue
        dist = MODULE_TO_DIST.get(module)
        if dist is None:
            problems.append(
                f"import {module} has no distribution mapping in this test"
            )
            continue
        if not _has_dist(pyproject, dist):
            problems.append(f"add {dist} to pyproject.toml dependencies")
        if not _has_dist(requirements, dist):
            problems.append(f"add {dist} to requirements.txt")
    if not any(token == "neo4j-graphrag[openai]" for token in pyproject):
        problems.append(
            "add neo4j-graphrag[openai] to pyproject.toml dependencies"
        )
    if not any(token == "neo4j-graphrag[openai]" for token in requirements):
        problems.append("add neo4j-graphrag[openai] to requirements.txt")
    assert not problems, (
        "Commit 0d85cce imported langchain, langchain_core, and "
        "langchain_openai, and OpenAIEmbeddings, but listed those "
        "distributions only in requirements.txt. pip install . cannot "
        "import the knowledge-graph builder.\n" + "\n".join(problems)
    )


def test_the_langchain_package_is_not_imported():
    offenders = []
    for path in sorted((ROOT / "graphqna").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            else:
                continue
            offenders += [
                f"{path.relative_to(ROOT)}:{node.lineno} imports {name}"
                for name in names
                if name.split(".")[0] == "langchain"
            ]
    assert not offenders, (
        "LangChain 1.x removed langchain.prompts, and importing it stopped the "
        "API and the CLI from starting. Import from langchain_core or "
        "langchain_openai instead.\n" + "\n".join(offenders)
    )

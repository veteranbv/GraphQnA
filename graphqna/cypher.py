"""Checks for Cypher that was written by a model."""

import re
from typing import Any, Dict, List

READ_ACCESS = "READ"
READ_ONLY_QUERY_TYPE = "r"

# apoc.cypher.* runs Cypher from a string, which is not part of the plan. The
# GenAI plugin of Neo4j (genai.*, ai.*) sends text to other services.
OUTSIDE_FUNCTION = re.compile(r"\b(?:apoc\.cypher|genai|ai)\.[\w.]+\(", re.IGNORECASE)


class WriteQueryError(ValueError):
    pass


class ExternalAccessError(ValueError):
    pass


def require_safe(summary: Any) -> None:
    """Refuse a query that could change data or reach outside the database.

    Takes the summary of EXPLAIN, which plans a query and does not run it.

    LOAD CSV and procedures such as apoc.load.json fetch files and web
    addresses, and Neo4j counts them as reading. The plan names each of them,
    however the query is written.
    """
    if summary.query_type != READ_ONLY_QUERY_TYPE:
        raise WriteQueryError(
            f"Refusing to run generated Cypher that is not read-only "
            f"(query type {summary.query_type!r})."
        )
    steps = [summary.plan]
    for step in steps:
        operator = step["operatorType"].split("@")[0]
        details = str(step.get("args", {}).get("Details", ""))
        if (
            operator == "LoadCSV"
            or (operator == "ProcedureCall" and not details.startswith("db."))
            or OUTSIDE_FUNCTION.search(details)
        ):
            raise ExternalAccessError(
                "Refusing to run generated Cypher that can reach outside the "
                "database. LOAD CSV, procedures other than db.* and functions "
                "of apoc.cypher and the GenAI plugin are not allowed."
            )
        steps.extend(step.get("children", []))


def run_read_only(session: Any, cypher: str) -> List[Dict[str, Any]]:
    """Run Cypher written by a model, and refuse it if it is not safe.

    Open the session with READ_ACCESS. The driver docs say that access mode is
    for routing and may not stop a write on every server, so ask the database
    to plan the query first.
    """
    require_safe(session.run(f"EXPLAIN {cypher}").consume())
    return session.run(cypher).data()


class CheckedDriver:
    """Does the same for Text2CypherRetriever, which runs its Cypher itself."""

    def __init__(self, driver: Any):
        self._driver = driver

    def execute_query(self, query_: str, **options: Any) -> Any:
        if not query_.startswith("EXPLAIN "):
            _, summary, _ = self._driver.execute_query(f"EXPLAIN {query_}", **options)
            require_safe(summary)
        return self._driver.execute_query(query_, **options)

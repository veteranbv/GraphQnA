from typing import Any, Dict, List

READ_ACCESS = "READ"
READ_ONLY_QUERY_TYPE = "r"


class WriteQueryError(ValueError):
    pass


def run_read_only(session: Any, cypher: str) -> List[Dict[str, Any]]:
    """Run Cypher written by a model, and refuse it if it could change data.

    Open the session with READ_ACCESS. The driver docs say that access mode is
    for routing and may not stop a write on every server, so ask the database
    to plan the query first. EXPLAIN does not run it.
    """
    query_type = session.run(f"EXPLAIN {cypher}").consume().query_type
    if query_type != READ_ONLY_QUERY_TYPE:
        raise WriteQueryError(
            f"Refusing to run generated Cypher that is not read-only "
            f"(query type {query_type!r})."
        )
    return session.run(cypher).data()

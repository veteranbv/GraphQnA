"""Turn search records into the sources shown with an answer.

Records are read with .get(), so a neo4j.Record or a plain dict works.
"""

from typing import Any, Dict


def plain(value: Any) -> Any:
    """Return a value the API can send as JSON. Neo4j dates become text."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return str(value)


def chunk_source(record: Any) -> Dict[str, Any]:
    """Source for the vector method: the chunk that matched."""
    node = record.get("node") or {}
    return {
        "text": node.get("text") or "",
        "chunk_index": node.get("index"),
        "score": record.get("score") or 0.0,
    }


def graph_source(record: Any) -> Dict[str, Any]:
    """Source for the graphrag method: the chunk, its entities and their links.

    A chunk with no entity comes back with one entry that is null throughout,
    because the query collects over an OPTIONAL MATCH. Leave those out.
    """
    return {
        "chunk_text": record.get("chunk_text") or "",
        "chunk_index": record.get("chunk_index"),
        "score": record.get("score") or 0.0,
        "entities": [
            plain(entity)
            for entity in record.get("entities") or []
            if entity.get("id") is not None
        ],
        "relationships": [
            plain(link)
            for link in record.get("relationships") or []
            if link.get("relationship") is not None
        ],
    }

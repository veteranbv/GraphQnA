import re

_IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")


class InvalidNeo4jIdentifier(ValueError):
    pass


def neo4j_label(raw: str) -> str:
    formatted = _camel_label(raw)
    _require_identifier(formatted, raw, "neo4j_label")
    return formatted


def neo4j_rel_type(raw: str) -> str:
    if not isinstance(raw, str):
        formatted = ""
    else:
        formatted = "_".join(word.upper() for word in raw.split())
    _require_identifier(formatted, raw, "neo4j_rel_type")
    return formatted


def _camel_label(raw: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    if " " in raw:
        return "".join(word.capitalize() for word in raw.split())
    if raw[0].islower():
        return raw[0].upper() + raw[1:]
    return raw


def _require_identifier(formatted: str, raw: str, formatter: str) -> None:
    if _IDENTIFIER.match(formatted):
        return
    raise InvalidNeo4jIdentifier(
        f"{raw!r} is not a bare Neo4j identifier ({formatted!r}). "
        f"Pass it through {formatter}() before interpolating it into Cypher."
    )

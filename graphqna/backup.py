"""Write the graph as Cypher statements that cypher-shell can load again."""

import math
import os
import stat
import tempfile
import uuid
from pathlib import Path
from typing import IO, Any, Dict, Tuple, Union

LONG_VECTOR = 20

NODES = "MATCH (n) RETURN elementId(n) AS id, labels(n) AS labels, properties(n) AS props"
RELATIONSHIPS = (
    "MATCH (s)-[r]->(t) RETURN elementId(s) AS source, elementId(t) AS target, "
    "type(r) AS type, properties(r) AS props"
)


def cypher_name(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def cypher_value(value: Any) -> str:
    """Return a value as a Cypher literal. Raise TypeError if there is none."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return repr(value)
    if isinstance(value, str):
        escaped = value.replace("\\", "\\\\").replace("'", "\\'")
        escaped = escaped.replace("\n", "\\n").replace("\r", "\\r")
        return f"'{escaped}'"
    if isinstance(value, list):
        return "[" + ", ".join(cypher_value(item) for item in value) + "]"
    if hasattr(value, "srid"):
        axes = ", ".join(f"{axis}: {number!r}" for axis, number in zip("xyz", value))
        return f"point({{srid: {value.srid}, {axes}}})"
    if hasattr(value, "iso_format"):
        kind = type(value).__name__.lower()
        if kind in ("datetime", "time") and value.tzinfo is None:
            kind = "local" + kind
        # iso_format() gives the offset; keep the name of the zone as well
        zone = getattr(getattr(value, "tzinfo", None), "zone", None)
        suffix = f"[{zone}]" if kind == "datetime" and zone else ""
        return f"{kind}('{value.iso_format()}{suffix}')"
    raise TypeError(f"cannot write a {type(value).__name__} value as Cypher")


def _properties(props: Dict[str, Any], **extra: Any) -> Tuple[str, int]:
    """Return the property map, and how many long vectors it leaves out."""
    kept = {
        key: value
        for key, value in props.items()
        if not (
            key == "embedding" and isinstance(value, list) and len(value) > LONG_VECTOR
        )
    }
    pairs = (
        f"{cypher_name(key)}: {cypher_value(value)}"
        for key, value in {**kept, **extra}.items()
    )
    return "{" + ", ".join(pairs) + "}", len(props) - len(kept)


def write_statements(tx: Any, out: IO[str], marker: str) -> Dict[str, int]:
    """Write the graph.

    While a backup is loaded, each node has the marker as a label and as a
    property with its old ID, so the relationships can find their nodes. The
    last statements remove both again. The marker must not be in the graph yet.
    """
    counts = {"nodes": 0, "relationships": 0, "embeddings_left_out": 0}
    name = cypher_name(marker)
    out.write("// GraphQnA backup. Load it into an empty database:\n")
    out.write("//   cypher-shell -f <this file>\n")
    out.write("// Embeddings are not included, so the vector, graphrag and hybrid methods\n")
    out.write("// cannot search a restored database.\n")
    out.write(f"CREATE INDEX {name} IF NOT EXISTS FOR (n:{name}) ON (n.{name});\n")
    out.write("CALL db.awaitIndexes(60);\n")
    for record in tx.run(NODES):
        props, left_out = _properties(record["props"], **{marker: record["id"]})
        labels = "".join(":" + cypher_name(label) for label in record["labels"])
        out.write(f"CREATE (n{labels}:{name} {props});\n")
        counts["nodes"] += 1
        counts["embeddings_left_out"] += left_out
    for record in tx.run(RELATIONSHIPS):
        props, left_out = _properties(record["props"])
        out.write(
            f"MATCH (s:{name} {{{name}: {cypher_value(record['source'])}}}), "
            f"(t:{name} {{{name}: {cypher_value(record['target'])}}}) "
            f"CREATE (s)-[:{cypher_name(record['type'])} {props}]->(t);\n"
        )
        counts["relationships"] += 1
        counts["embeddings_left_out"] += left_out
    out.write(f"DROP INDEX {name};\n")
    out.write(f"MATCH (n:{name}) REMOVE n.{name}, n:{name};\n")
    return counts


def write_backup(tx: Any, output_path: Union[str, Path]) -> Dict[str, int]:
    """Write the backup, and only replace output_path when it is complete.

    A new file is readable by its owner only, because it holds the text of the
    documents. A file that is replaced keeps its permissions.
    """
    path = Path(output_path).resolve()
    handle, name = tempfile.mkstemp(
        prefix=f"{path.name}.", suffix=".partial", dir=path.parent
    )
    partial = Path(name)
    try:
        with open(handle, "w", encoding="utf-8") as out:
            counts = write_statements(tx, out, f"_graphqna_backup_{uuid.uuid4().hex}")
        if path.exists():
            os.chmod(partial, stat.S_IMODE(path.stat().st_mode))
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)
    return counts

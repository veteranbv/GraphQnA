"""Write the graph as Cypher statements that cypher-shell can load again."""

import math
import os
from pathlib import Path
from typing import IO, Any, Dict, List, Tuple, Union

# Nodes get this label and property while a backup is loaded, so the
# relationships can find them. The last statements remove both again.
BACKUP_LABEL = "_GraphQnABackup"
BACKUP_ID = "_backup_id"
BACKUP_INDEX = "graphqna_backup_id"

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


def _properties(props: Dict[str, Any]) -> Tuple[str, int]:
    """Return the property map, and how many long vectors it leaves out."""
    kept = {
        key: value
        for key, value in props.items()
        if not (
            key == "embedding" and isinstance(value, list) and len(value) > LONG_VECTOR
        )
    }
    pairs = (f"{cypher_name(key)}: {cypher_value(value)}" for key, value in kept.items())
    return "{" + ", ".join(pairs) + "}", len(props) - len(kept)


def write_statements(tx: Any, out: IO[str]) -> Dict[str, int]:
    counts = {"nodes": 0, "relationships": 0, "embeddings_left_out": 0}
    label, index = cypher_name(BACKUP_LABEL), cypher_name(BACKUP_INDEX)
    backup_id = cypher_name(BACKUP_ID)
    out.write("// GraphQnA backup. Load it into an empty database:\n")
    out.write("//   cypher-shell -f <this file>\n")
    out.write("// Embeddings are not included, so the vector, graphrag and hybrid methods\n")
    out.write("// cannot search a restored database.\n")
    out.write(f"CREATE INDEX {index} FOR (n:{label}) ON (n.{backup_id});\n")
    out.write("CALL db.awaitIndexes(60);\n")
    for record in tx.run(NODES):
        props, left_out = _properties({**record["props"], BACKUP_ID: record["id"]})
        labels: List[str] = [*record["labels"], BACKUP_LABEL]
        names = "".join(":" + cypher_name(name) for name in labels)
        out.write(f"CREATE (n{names} {props});\n")
        counts["nodes"] += 1
        counts["embeddings_left_out"] += left_out
    for record in tx.run(RELATIONSHIPS):
        props, left_out = _properties(record["props"])
        out.write(
            f"MATCH (s:{label} {{{backup_id}: {cypher_value(record['source'])}}}), "
            f"(t:{label} {{{backup_id}: {cypher_value(record['target'])}}}) "
            f"CREATE (s)-[:{cypher_name(record['type'])} {props}]->(t);\n"
        )
        counts["relationships"] += 1
        counts["embeddings_left_out"] += left_out
    out.write(f"DROP INDEX {index};\n")
    out.write(f"MATCH (n:{label}) REMOVE n.{backup_id}, n:{label};\n")
    return counts


def write_backup(tx: Any, output_path: Union[str, Path]) -> Dict[str, int]:
    """Write the backup, and only replace output_path when it is complete."""
    path = Path(output_path)
    partial = path.with_name(path.name + ".partial")
    try:
        with open(partial, "w", encoding="utf-8") as out:
            counts = write_statements(tx, out)
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)
    return counts

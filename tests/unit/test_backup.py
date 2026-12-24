import io
import re
import stat
from types import SimpleNamespace

import pytest

from graphqna.backup import cypher_name, cypher_value, write_backup, write_statements


class Tx:
    """Answers the two export queries with fixed records."""

    def __init__(self, nodes, relationships=()):
        self.nodes, self.relationships = nodes, relationships

    def run(self, query):
        return iter(self.relationships if "-[r]->" in query else self.nodes)


def _temporal(kind, text, tzinfo=None):
    return type(kind, (), {"iso_format": lambda self: text, "tzinfo": tzinfo})()


NODES = [
    {"id": "4:a:0", "labels": ["Chunk", "Note"], "props": {"text": "it's"}},
    {"id": "4:a:1", "labels": ["Document"], "props": {}},
]
LINKS = [
    {"source": "4:a:0", "target": "4:a:1", "type": "PART_OF", "props": {"n": 1}},
]


def _statements(tx):
    out = io.StringIO()
    counts = write_statements(tx, out, "_marker")
    lines = out.getvalue().splitlines()
    return counts, [line for line in lines if not line.startswith("//")]


def test_each_node_is_written_once_with_all_its_labels():
    counts, statements = _statements(Tx(NODES, LINKS))
    creates = [line for line in statements if line.startswith("CREATE (n")]
    assert creates == [
        "CREATE (n:`Chunk`:`Note`:`_marker` "
        "{`text`: 'it\\'s', `_marker`: '4:a:0'});",
        "CREATE (n:`Document`:`_marker` {`_marker`: '4:a:1'});",
    ]
    assert counts == {"nodes": 2, "relationships": 1, "embeddings_left_out": 0}


def test_relationships_find_their_nodes_by_the_id_in_the_backup():
    _, statements = _statements(Tx(NODES, LINKS))
    links = [line for line in statements if line.startswith("MATCH (s")]
    assert links == [
        "MATCH (s:`_marker` {`_marker`: '4:a:0'}), "
        "(t:`_marker` {`_marker`: '4:a:1'}) "
        "CREATE (s)-[:`PART_OF` {`n`: 1}]->(t);"
    ]
    assert statements[-1] == "MATCH (n:`_marker`) REMOVE n.`_marker`, n:`_marker`;"


def test_embeddings_are_left_out_and_counted():
    props = {"text": "a", "embedding": [0.1] * 21}
    counts, statements = _statements(Tx([{**NODES[0], "props": props}]))
    assert counts["embeddings_left_out"] == 1
    assert not any("embedding" in line for line in statements)
    counts, statements = _statements(Tx([{**NODES[0], "props": {"embedding": [0.5]}}]))
    assert counts["embeddings_left_out"] == 0
    assert any("`embedding`: [0.5]" in line for line in statements)


@pytest.mark.parametrize(
    "value, literal",
    [
        (None, "null"),
        (True, "true"),
        (2, "2"),
        (1e-09, "1e-09"),
        (float("inf"), "Infinity"),
        (float("-inf"), "-Infinity"),
        (float("nan"), "NaN"),
        ("a\\b'c\nd\re", "'a\\\\b\\'c\\nd\\re'"),
        (["a", 1], "['a', 1]"),
        (_temporal("Date", "2026-12-24"), "date('2026-12-24')"),
        (_temporal("DateTime", "2026-12-24T08:00"), "localdatetime('2026-12-24T08:00')"),
        (
            _temporal("DateTime", "2026-12-24T08:00+01:00", SimpleNamespace(zone=None)),
            "datetime('2026-12-24T08:00+01:00')",
        ),
        (
            _temporal(
                "DateTime",
                "2026-12-24T08:00+01:00",
                SimpleNamespace(zone="Europe/Paris"),
            ),
            "datetime('2026-12-24T08:00+01:00[Europe/Paris]')",
        ),
        (_temporal("Time", "08:00:00"), "localtime('08:00:00')"),
        (_temporal("Duration", "P1D"), "duration('P1D')"),
    ],
)
def test_values_are_written_as_cypher(value, literal):
    assert cypher_value(value) == literal


def test_a_point_is_written_with_its_axes():
    class Point(tuple):
        srid = 4326

    assert cypher_value(Point((2.5, 1.5))) == "point({srid: 4326, x: 2.5, y: 1.5})"


def test_names_with_a_backtick_are_escaped():
    assert cypher_name("Odd `Label") == "`Odd ``Label`"


def test_a_failed_backup_keeps_the_previous_file(tmp_path):
    path = tmp_path / "backup.cypher"
    write_backup(Tx(NODES, LINKS), path)
    good = path.read_text()
    assert good.count("CREATE (n") == 2
    bad = {"id": "4:a:2", "labels": ["Bad"], "props": {"b": SimpleNamespace()}}
    with pytest.raises(TypeError, match="SimpleNamespace"):
        write_backup(Tx([*NODES, bad]), path)
    assert path.read_text() == good
    assert [entry.name for entry in tmp_path.iterdir()] == ["backup.cypher"]


def test_each_backup_has_its_own_marker(tmp_path):
    """An interrupted restore leaves its marker in the database. The next
    backup must keep that label and property like any other data."""
    first, second = tmp_path / "first", tmp_path / "second"
    write_backup(Tx(NODES), first)
    marker = re.search(r"INDEX `([^`]+)`", first.read_text()).group(1)
    left_over = {"id": "4:b:0", "labels": ["A", marker], "props": {marker: "4:a:0"}}
    write_backup(Tx([left_over]), second)
    text = second.read_text()
    assert f"CREATE (n:`A`:`{marker}`:`_graphqna_backup_" in text
    assert f"{{`{marker}`: '4:a:0', `_graphqna_backup_" in text
    assert f"REMOVE n.`{marker}`" not in text


def test_a_new_backup_is_private_and_an_old_one_keeps_its_permissions(tmp_path):
    path = tmp_path / "backup.cypher"
    write_backup(Tx(NODES), path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    for mode in (0o640, 0o600):
        path.chmod(mode)
        write_backup(Tx(NODES), path)
        assert stat.S_IMODE(path.stat().st_mode) == mode


def test_a_link_to_the_backup_stays_a_link(tmp_path):
    target, link = tmp_path / "target", tmp_path / "link"
    target.write_text("old")
    link.symlink_to(target)
    write_backup(Tx(NODES), link)
    assert link.is_symlink()
    assert "CREATE (n" in target.read_text()

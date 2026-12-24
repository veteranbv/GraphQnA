"""The Cypher itself needs Neo4j. These tests hold the order, the parameters and the conditions."""

import asyncio
import importlib.util
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from graphqna.models.document import Document, DocumentMetadata

PATH = Path(__file__).resolve().parents[2] / "graphqna/ingest/versions.py"
spec = importlib.util.spec_from_file_location("graphqna_versions", PATH)
versions = importlib.util.module_from_spec(spec)
spec.loader.exec_module(versions)


class Database:
    """Answers the first query of a transaction, and writes down all of them."""

    def __init__(self, found=None, stored=False):
        self.found, self.stored = found, stored
        self.transactions = []

    def execute_read(self, query, params=None):
        self.transactions.append([(" ".join(query.split()), params)])
        return [{"stored": self.stored, "version": "17-a"}]

    @contextmanager
    def session(self):
        yield SimpleNamespace(execute_write=self.execute_write)

    def execute_write(self, work, *args):
        self.transactions.append([])
        if isinstance(work, str):
            return self.run(work, **args[0])
        return work(SimpleNamespace(run=self.run), *args)

    def run(self, query, **params):
        self.transactions[-1].append((" ".join(query.split()), params))
        return SimpleNamespace(single=lambda: self.found, consume=lambda: None)


def _settings(model="m", chunk_size=1000, chunk_overlap=200):
    return SimpleNamespace(
        llm=SimpleNamespace(embedding_model=model),
        chunking=SimpleNamespace(chunk_size=chunk_size, chunk_overlap=chunk_overlap),
        graph=SimpleNamespace(
            document_label="Document", part_of_document_rel="PART_OF_DOCUMENT", from_chunk_rel="FROM_CHUNK"
        ),
    )


def _document(text="text"):
    return Document(text=text, metadata=DocumentMetadata(source="a.md"))


def _checksum(text="text", **settings):
    db = Database()
    versions.DocumentVersions(db, _settings(**settings)).is_stored(_document(text))
    return db.transactions[0][0][1]["checksum"]


@pytest.mark.parametrize("stored", [True, False])
def test_a_document_is_stored_when_there_is_only_this_version(stored):
    db = Database(stored=stored)
    assert versions.DocumentVersions(db, _settings()).is_stored(_document()) is stored
    [[(query, params)]] = db.transactions
    assert query == (
        "MATCH (d:Document {source: $source}) "
        "RETURN count(d) = 1 AND collect(properties(d).checksum) = [$checksum] AS stored"
    )
    assert params == {"source": "a.md", "checksum": _checksum()}


def test_the_text_and_the_settings_make_the_version():
    """After a change of the embedding model the stored vectors are of no use."""
    others = [
        _checksum("text."),
        _checksum("text\ud800"),
        _checksum(model="n"),
        _checksum(chunk_size=999),
        _checksum(chunk_overlap=199),
    ]
    assert len({_checksum(), *others}) == 6


def test_versions_are_ordered_by_the_start_of_the_ingest():
    db = Database()
    assert versions.DocumentVersions(db, _settings()).new_version() == "17-a"
    assert db.transactions == [
        [("RETURN toString(datetime().epochMillis) + '-' + randomUUID() AS version", None)]
    ]


def test_only_versions_that_started_earlier_are_replaced():
    """Two ingests of the same file deleted the documents of each other, and both reported success."""
    db = Database(found={"too_late": False, "ids": ["4:x:1", "4:x:2"], "versions": ["v1"]})
    versions.DocumentVersions(db, _settings()).replace_older("v3", ["a -X-> b"])
    [[(find, params), *deletes]] = db.transactions
    assert find.startswith("MATCH (new:Document {version: $version}) SET new.__relationships = $relationships ")
    assert "OPTIONAL MATCH (other:Document {source: new.source}) WHERE other <> new WITH" in find
    assert "[d IN others WHERE d.version IS NULL OR d.version < new.version] AS older" in find
    # The ingest of a newer version that is not complete can still fail
    assert "any(d IN others WHERE d.version > new.version AND properties(d).checksum IS NOT NULL) AS too_late" in find
    assert "CASE WHEN too_late THEN [new] ELSE older END AS outdated" in find
    assert params == {"version": "v3", "relationships": ["a -X-> b"]}
    assert len(deletes) == 5
    assert all(p == {"version": "v3", "ids": ["4:x:1", "4:x:2"], "versions": ["v1"]} for _, p in deletes)


@pytest.mark.parametrize(
    "found, deletes",
    [(None, 0), ({"too_late": True, "ids": ["4:x:3"], "versions": ["v3"]}, 5)],
)
def test_an_ingest_that_was_overtaken_is_an_error(found, deletes):
    db = Database(found=found)
    with pytest.raises(RuntimeError, match="a later ingest of the same file has finished"):
        versions.DocumentVersions(db, _settings()).replace_older("v3", [])
    assert len(db.transactions[0]) == 1 + deletes


def test_the_first_version_deletes_nothing():
    db = Database(found={"too_late": False, "ids": [], "versions": []})
    versions.DocumentVersions(db, _settings()).replace_older("v3", [])
    assert len(db.transactions[0]) == 1


def test_a_finished_version_gets_its_checksum():
    db = Database()
    versions.DocumentVersions(db, _settings()).finish(_document(), "v3")
    [[(query, params)]] = db.transactions
    assert query == "MATCH (d:Document {version: $version}) SET d.checksum = $checksum"
    assert params == {"version": "v3", "checksum": _checksum()}


def test_what_another_document_supports_stays():
    db = Database(found={"too_late": False, "ids": ["4:x:1"], "versions": ["v1"]})
    versions.DocumentVersions(db, _settings()).replace_older("v3", [])
    relationships, documents, copies, fact_links, facts = [query for query, _ in db.transactions[0][1:]]

    assert relationships.startswith(
        "MATCH (old:Document) WHERE elementId(old) IN $ids "
        "MATCH (old)<-[:PART_OF_DOCUMENT]-(chunk)<-[:FROM_CHUNK]-(a)-[r]->(b)-[:FROM_CHUNK]->(chunk) "
        "WITH old, a, r, b, "
        "toStringOrNull(a.name) + ' -' + type(r) + '-> ' + toStringOrNull(b.name) AS key "
    )
    assert versions.relationship_key("a", "X", "b") == "a -X-> b"
    assert "WHERE key IN old.__relationships AND NOT EXISTS {" in relationships
    assert "NOT elementId(other) IN $ids AND coalesce(other.version, '') <> $version" in relationships
    assert (
        "AND (key IN other.__relationships OR (other.__relationships IS NULL "
        "AND EXISTS { (b)-[:FROM_CHUNK]->(c) }))" in relationships
    )
    assert relationships.endswith("WITH DISTINCT r DELETE r")

    assert documents.startswith("MATCH (old:Document) WHERE elementId(old) IN $ids ")
    assert copies.startswith("MATCH (chunk:__ChunkCopy__) WHERE chunk.version IN $versions ")
    for query in (documents, copies):
        assert "OPTIONAL MATCH (chunk)-[:PART_OF_DOCUMENT]->(old)" in query
        assert "FOREACH (node IN outdated | DETACH DELETE node)" in query
        assert query.endswith("WITH entity WHERE NOT EXISTS { (entity)-[:FROM_CHUNK]->() } DETACH DELETE entity")

    rest = (
        "WHERE any(v IN x.__versions WHERE v IN $versions) "
        "SET x.__versions = [v IN x.__versions WHERE NOT v IN $versions] "
        "WITH x WHERE size(x.__versions) = 0"
    )
    assert fact_links == f"MATCH ()-[x]->() {rest} DELETE x"
    assert facts == f"MATCH (x) {rest} DETACH DELETE x"


class LockingDatabase:
    """MERGE waits for the transaction that holds the lock, as in Neo4j."""

    def __init__(self):
        self.lock, self.steps = threading.Lock(), []

    @contextmanager
    def session(self):
        yield SimpleNamespace(
            execute_write=lambda work: work(SimpleNamespace(run=self.run)),
            begin_transaction=lambda: SimpleNamespace(run=self.run, rollback=self.rollback),
        )
        self.steps.append("close")

    def run(self, query):
        query = " ".join(query.split())
        if query.startswith("MERGE"):
            assert self.lock.acquire(timeout=10)
        self.steps.append(query)
        return SimpleNamespace(consume=lambda: None)

    def rollback(self):
        self.steps.append("rollback")
        self.lock.release()


def test_the_lock_is_a_transaction_that_stores_nothing():
    db = LockingDatabase()
    lock = versions.WriteLock(db)
    lock.release()
    asyncio.run(lock.acquire())
    assert db.steps == [
        "CREATE CONSTRAINT __IngestLock__ IF NOT EXISTS FOR (lock:__IngestLock__) REQUIRE lock.id IS UNIQUE",
        "MERGE (:__IngestLock__ {id: 1})",
    ]
    lock.release()
    lock.release()
    assert db.steps[2:] == ["rollback", "close"]


def test_a_batch_waits_without_stopping_the_event_loop():
    """All files of a batch share one event loop. If a waiting file stops it, the lock is never released."""
    db = LockingDatabase()
    inside, most = [], []

    async def ingest(name):
        lock = versions.WriteLock(db)
        for _ in range(2):
            await lock.acquire()
            inside.append(name)
            most.append(len(inside))
            await asyncio.sleep(0.01)
            inside.remove(name)
            lock.release()

    async def batch():
        await asyncio.wait_for(asyncio.gather(*map(ingest, "abcd")), timeout=8)

    asyncio.run(batch())
    asyncio.run(batch())
    assert most == [1] * 16


def test_a_lock_that_fails_leaves_no_session_open():
    db = LockingDatabase()

    def fail(query):
        if query.startswith("MERGE"):
            raise OSError("connection lost")
        return SimpleNamespace(consume=lambda: None)

    db.run, db.rollback = fail, lambda: db.steps.append("rollback")
    lock = versions.WriteLock(db)
    with pytest.raises(OSError):
        asyncio.run(lock.acquire())
    lock.release()
    assert db.steps == ["rollback"]

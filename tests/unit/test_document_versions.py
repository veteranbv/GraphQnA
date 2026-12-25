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
        return [{"stored": self.stored}]

    @contextmanager
    def session(self):
        yield SimpleNamespace(execute_write=self.execute_write)

    def execute_write(self, work, *args):
        self.transactions.append([])
        if isinstance(work, str):
            self.run(work, **args[0])
            return self.found
        return work(SimpleNamespace(run=self.run), *args)

    def run(self, query, **params):
        self.transactions[-1].append((" ".join(query.split()), params))
        return SimpleNamespace(single=lambda: self.found, consume=lambda: None)


def _settings(model="m", dimensions=3, embedding_property="embedding", chunk_size=1000, chunk_overlap=200):
    return SimpleNamespace(
        llm=SimpleNamespace(embedding_model=model),
        vector=SimpleNamespace(dimensions=dimensions, embedding_property=embedding_property),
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
        "RETURN count(d) = 1 AND collect(properties(d).checksum) = [$checksum] AND sum(COUNT { "
        # A backup has no embeddings, and --skip-existing skipped every restored document
        "(d)<-[:PART_OF_DOCUMENT]-(chunk) WHERE properties(chunk)[$embedding] IS NULL }) = 0 AS stored"
    )
    assert params == {"source": "a.md", "checksum": _checksum(), "embedding": "embedding"}


def test_the_text_and_the_settings_make_the_version():
    """After a change of the embedding settings, a search does not find the stored vectors."""
    others = [
        _checksum("text."),
        _checksum("text\ud800"),
        _checksum(model="n"),
        _checksum(dimensions=4),
        _checksum(embedding_property="vector"),
        _checksum(chunk_size=999),
        _checksum(chunk_overlap=199),
    ]
    assert len({_checksum(), *others}) == 8


def test_versions_that_started_earlier_are_replaced():
    """Two ingests of the same file deleted the documents of each other, and both reported success."""
    db = Database(found={"ids": ["4:x:1", "4:x:2"], "versions": ["v1"]})
    versions.DocumentVersions(db, _settings()).replace_older("v3", lambda tx: tx.run("facts"))
    [[(find, params), *deletes, facts]] = db.transactions
    assert find == (
        "MATCH (new:Document {version: $version}) MATCH (old:Document {source: new.source}) "
        "WHERE old.version IS NULL OR old.version < new.version "
        "RETURN collect(elementId(old)) AS ids, collect(old.version) AS versions"
    )
    assert params == {"version": "v3"}
    assert len(deletes) == 5
    assert all(p == {"ids": ["4:x:1", "4:x:2"], "versions": ["v1"]} for _, p in deletes)
    # In the same transaction, so that the old version stays when the facts cannot be written
    assert facts == ("facts", {})


def test_the_first_version_deletes_nothing():
    db = Database(found={"ids": [], "versions": []})
    versions.DocumentVersions(db, _settings()).replace_older("v3", lambda tx: tx.run("facts"))
    assert [query for query, _ in db.transactions[0][1:]] == ["facts"]


def test_a_version_starts_with_its_relationships():
    db = Database(found={"id": "4:x:3", "too_late": False})
    versions.DocumentVersions(db, _settings()).start("v3", ["a -X-> b"])
    [[(query, params)]] = db.transactions
    assert query == (
        "MATCH (new:Document {version: $version}) SET new.__relationships = $relationships "
        "RETURN elementId(new) AS id, EXISTS { MATCH (d:Document {source: new.source}) "
        # The ingest of a newer version that is not complete can still fail
        "WHERE d.version > new.version AND properties(d).checksum IS NOT NULL } AS too_late"
    )
    assert params == {"version": "v3", "relationships": ["a -X-> b"]}


@pytest.mark.parametrize("found, deletes", [(None, 0), ({"id": "4:x:3", "too_late": True}, 5)])
def test_an_ingest_that_was_overtaken_is_an_error(found, deletes):
    db = Database(found=found)
    with pytest.raises(RuntimeError, match="a later ingest of the same file has finished"):
        versions.DocumentVersions(db, _settings()).start("v3", [])
    [[_, *queries]] = db.transactions
    assert len(queries) == deletes
    assert all(params == {"ids": ["4:x:3"], "versions": ["v3"]} for _, params in queries)


def test_a_finished_version_gets_its_checksum():
    db = Database(found={"version": "v3"})
    versions.DocumentVersions(db, _settings()).finish(_document(), "v3")
    [[(query, params)]] = db.transactions
    assert query == "MATCH (d:Document {version: $version}) SET d.checksum = $checksum RETURN d.version AS version"
    assert params == {"version": "v3", "checksum": _checksum()}


def test_a_version_that_is_gone_is_not_finished():
    with pytest.raises(RuntimeError, match="was removed during the ingest"):
        versions.DocumentVersions(Database(), _settings()).finish(_document(), "v3")


def test_what_another_document_supports_stays():
    db = Database(found={"ids": ["4:x:1"], "versions": ["v1"]})
    versions.DocumentVersions(db, _settings()).replace_older("v3", lambda tx: None)
    relationships, documents, copies, fact_links, facts = [query for query, _ in db.transactions[0][1:]]

    assert relationships.startswith(
        "MATCH (old:Document) WHERE elementId(old) IN $ids "
        "MATCH (old)<-[:PART_OF_DOCUMENT]-(chunk)<-[:FROM_CHUNK]-(a)-[r]->(b)-[:FROM_CHUNK]->(chunk) "
        "WITH old, a, r, b, reduce(keys = [], x IN labels(a) | keys + [y IN labels(b) | "
        "'(' + x + ' ' + toStringOrNull(a.name) + ') -' + type(r) "
        "+ '-> (' + y + ' ' + toStringOrNull(b.name) + ')']) AS keys "
    )
    assert versions.relationship_key("A", "a", "X", "B", "b") == "(A a) -X-> (B b)"
    assert "WHERE any(key IN keys WHERE key IN old.__relationships) AND NOT EXISTS {" in relationships
    assert (
        "WHERE NOT elementId(other) IN $ids AND (any(key IN keys WHERE key IN other.__relationships) "
        "OR (other.__relationships IS NULL AND EXISTS { (b)-[:FROM_CHUNK]->(c) }))" in relationships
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
            execute_write=lambda work, *args: work(SimpleNamespace(run=self.run), *args),
            begin_transaction=self.begin_transaction,
        )
        self.steps.append("close")

    def run(self, query):
        query = " ".join(query.split())
        if query.startswith("MERGE"):
            assert self.lock.acquire(timeout=10)
        self.steps.append(query)
        return SimpleNamespace(consume=lambda: None, single=lambda: {"version": "17"})

    @contextmanager
    def counting(self):
        """Closing a transaction without a commit is a rollback."""
        yield SimpleNamespace(run=self.run, commit=lambda: self.steps.append("commit"))
        self.lock.release()

    def begin_transaction(self):
        transaction = self.counting()
        transaction.run, transaction.rollback = self.run, self.rollback
        return transaction

    def rollback(self):
        self.steps.append("rollback")
        self.lock.release()


def test_the_lock_is_a_transaction_that_stores_nothing():
    db = LockingDatabase()
    lock = versions.WriteLock(db)
    lock.release()
    asyncio.run(lock.acquire())
    assert db.steps == [
        "CREATE CONSTRAINT __IngestLock__ IF NOT EXISTS FOR (n:__IngestLock__) REQUIRE n.id IS UNIQUE",
        "MERGE (:__IngestLock__ {id: 1})",
    ]
    lock.release()
    lock.release()
    assert db.steps[2:] == ["rollback", "close"]


def test_the_number_of_a_version_is_higher_than_all_before_it():
    """Two ingests that started in the same millisecond had no order, and the older text could win."""
    db = LockingDatabase()
    with versions.DocumentVersions(db, _settings()).new_version() as version:
        # The next ingest has to wait until this one has read its file
        assert (version, db.lock.locked()) == ("17", True)
        db.steps.append("read")
    assert not db.lock.locked()
    assert db.steps == [
        "CREATE CONSTRAINT __IngestVersion__ IF NOT EXISTS FOR (n:__IngestVersion__) REQUIRE n.id IS UNIQUE",
        "MERGE (counter:__IngestVersion__ {id: 1}) SET counter.locked = true "
        "WITH counter, properties(counter).last AS last, datetime().epochMillis AS now "
        "SET counter.last = CASE WHEN last >= now THEN last + 1 ELSE now END "
        "RETURN toString(counter.last) AS version",
        "read",
        "commit",
        "close",
    ]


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

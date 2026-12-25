"""Versions of a document in the database, and the lock for writing to it.

Each ingest stores a document as a new version. When its graph is stored, the new version
replaces the ones that started before it. If two ingests of the same file overlap, the one that
started last wins, and the other one reports an error.
"""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from typing import Any, Callable, Iterator, List

from graphqna.config.settings import Settings
from graphqna.models.document import Document

# Names with two underscores are internal, and the kg method leaves them out of its schema.

# On nodes and relationships of the KnowledgeGraphImporter: the versions they come from
VERSIONS = "__versions"
# In VERSIONS: something was there before graphqna wrote this list, so it must stay
UNKNOWN = "unknown"
# On documents: the relationships that neo4j-graphrag found in them. They cannot have a list
# themselves, because the library merges them and keeps only one of the lists.
RELATIONSHIPS = "__relationships"
# Label of the chunks that neo4j-graphrag stores, until the links are moved
CHUNK_COPY = "__ChunkCopy__"
LOCK = "__IngestLock__"
# The only node that stays. It has the number of the last version.
COUNTER = "__IngestVersion__"

# One thread, because the files of a batch share the connections and the event loop
_waiting = ThreadPoolExecutor(max_workers=1)


def relationship_key(
    source_label: str, source: Any, type_: str, target_label: str, target: Any
) -> str:
    # neo4j-graphrag merges two entities when they have the same label and the same name
    return f"({source_label} {source}) -{type_}-> ({target_label} {target})"


def _one_node(tx: Any, label: str) -> None:
    # With the constraint, MERGE waits for the transaction that merges the same node
    query = f"CREATE CONSTRAINT {label} IF NOT EXISTS FOR (n:{label}) REQUIRE n.id IS UNIQUE"
    tx.run(query).consume()


class WriteLock:
    """Lets one ingest at a time write to the database, also between processes.

    neo4j-graphrag needs this. While it writes, it finds its new nodes by a temporary property,
    and at the end it removes that property from all nodes, also from those of another ingest.
    Then it merges the entities of the whole database.

    The lock is an open transaction, so Neo4j releases it when the process ends.
    """

    def __init__(self, db: Any):
        self.db = db
        self._held = ExitStack()

    async def acquire(self) -> None:
        self._held = await asyncio.get_running_loop().run_in_executor(_waiting, self._wait)

    def release(self) -> None:
        self._held.close()

    def _wait(self) -> ExitStack:
        with ExitStack() as held:
            session = held.enter_context(self.db.session())
            session.execute_write(_one_node, LOCK)
            transaction = session.begin_transaction()
            # The node is never stored
            held.callback(transaction.rollback)
            transaction.run(f"MERGE (:{LOCK} {{id: 1}})").consume()
            return held.pop_all()


REMOVED = (
    "The document was removed during the ingest, for example because a later ingest of the same"
    " file has finished"
)


class DocumentVersions:
    """Replaces the older versions of a document."""

    def __init__(self, db: Any, settings: Settings):
        self.db = db
        self.settings = settings

    @contextmanager
    def new_version(self) -> Iterator[str]:
        """
        Get the number of the next version, which is higher than all numbers before it.

        The next ingest gets its number after this block. Read the file inside, so that the
        highest number has the newest text.
        """
        # The clock is for a database that was cleared. The dummy property locks the node before
        # the number is read. All numbers have 13 digits, so they can be compared as text.
        query = f"""
        MERGE (counter:{COUNTER} {{id: 1}})
        SET counter.locked = true
        WITH counter, properties(counter).last AS last, datetime().epochMillis AS now
        SET counter.last = CASE WHEN last >= now THEN last + 1 ELSE now END
        RETURN toString(counter.last) AS version
        """
        with self.db.session() as session:
            session.execute_write(_one_node, COUNTER)
            with session.begin_transaction() as transaction:
                yield transaction.run(query).single()["version"]
                transaction.commit()

    def is_stored(self, document: Document) -> bool:
        """
        Check whether this text, and no other version of the document, is in the database.

        Other settings for the embeddings or the chunks make it another version, because a
        search with these settings does not find the stored chunks. It also does not find them
        after a backup was restored, because the embeddings are not in it.
        """
        graph = self.settings.graph
        query = f"""
        MATCH (d:{graph.document_label} {{source: $source}})
        RETURN count(d) = 1 AND collect(properties(d).checksum) = [$checksum] AND sum(COUNT {{
            (d)<-[:{graph.part_of_document_rel}]-(chunk) WHERE properties(chunk)[$embedding] IS NULL
        }}) = 0 AS stored
        """
        params = {
            "source": document.metadata.source,
            "checksum": self._checksum(document),
            "embedding": self.settings.vector.embedding_property,
        }
        return self.db.execute_read(query, params)[0]["stored"]

    def start(self, version: str, relationships: List[str]) -> None:
        """
        Prepare a version for its graph.

        Args:
            version: Version of the document that was stored
            relationships: Keys of the relationships that will be stored for it

        Raises:
            RuntimeError: If the version is gone, or a later ingest of the same file has finished
        """
        with self.db.session() as session:
            if not session.execute_write(self._start, version, relationships):
                raise RuntimeError(REMOVED)

    def replace_older(self, version: str, write_facts: Callable[[Any], None]) -> None:
        """
        Remove the older versions with everything that only they mention.

        Args:
            version: Version of the document that was stored
            write_facts: Writes the facts of the version. It gets the transaction, and runs again
                after a deadlock. If it fails, the older versions stay.
        """
        with self.db.session() as session:
            session.execute_write(self._replace_older, version, write_facts)

    def finish(self, document: Document, version: str) -> None:
        """Mark a version as complete."""
        query = f"""
        MATCH (d:{self.settings.graph.document_label} {{version: $version}})
        SET d.checksum = $checksum
        RETURN d.version AS version
        """
        params = {"version": version, "checksum": self._checksum(document)}
        if not self.db.execute_write(query, params):
            raise RuntimeError(REMOVED)

    def _start(self, tx: Any, version: str, relationships: List[str]) -> bool:
        label = self.settings.graph.document_label
        # A newer version counts when it is complete, because its ingest can still fail
        found = tx.run(
            f"""
            MATCH (new:{label} {{version: $version}})
            SET new.{RELATIONSHIPS} = $relationships
            RETURN elementId(new) AS id, EXISTS {{
                MATCH (d:{label} {{source: new.source}})
                WHERE d.version > new.version AND properties(d).checksum IS NOT NULL
            }} AS too_late
            """,
            version=version,
            relationships=relationships,
        ).single()
        if found and found["too_late"]:
            self._delete(tx, [found["id"]], [version])
        return bool(found) and not found["too_late"]

    def _replace_older(self, tx: Any, version: str, write_facts: Callable[[Any], None]) -> None:
        label = self.settings.graph.document_label
        older = tx.run(
            f"""
            MATCH (new:{label} {{version: $version}})
            MATCH (old:{label} {{source: new.source}})
            WHERE old.version IS NULL OR old.version < new.version
            RETURN collect(elementId(old)) AS ids, collect(old.version) AS versions
            """,
            version=version,
        ).single()
        if older["ids"]:
            self._delete(tx, older["ids"], older["versions"])
        write_facts(tx)

    def _delete(self, tx: Any, ids: List[str], versions: List[str]) -> None:
        graph = self.settings.graph
        part_of, from_chunk = graph.part_of_document_rel, graph.from_chunk_rel
        # Relationships between entities that both stay. A document without a list was stored
        # before there were lists. If it mentions both entities, it may be the source.
        # The relationships of the new version are still separate ones. Most keys have an internal
        # label, so they are in no list.
        relationships = f"""
        MATCH (old:{graph.document_label}) WHERE elementId(old) IN $ids
        MATCH (old)<-[:{part_of}]-(chunk)<-[:{from_chunk}]-(a)-[r]->(b)-[:{from_chunk}]->(chunk)
        WITH old, a, r, b, reduce(keys = [], x IN labels(a) | keys + [y IN labels(b) |
            '(' + x + ' ' + toStringOrNull(a.name) + ') -' + type(r)
            + '-> (' + y + ' ' + toStringOrNull(b.name) + ')']) AS keys
        WHERE any(key IN keys WHERE key IN old.{RELATIONSHIPS}) AND NOT EXISTS {{
            MATCH (a)-[:{from_chunk}]->(c)-[:{part_of}]->(other)
            WHERE NOT elementId(other) IN $ids
              AND (any(key IN keys WHERE key IN other.{RELATIONSHIPS})
                   OR (other.{RELATIONSHIPS} IS NULL AND EXISTS {{ (b)-[:{from_chunk}]->(c) }}))
        }}
        WITH DISTINCT r
        DELETE r
        """
        # Documents and their chunks, and the copies of an ingest that failed
        documents = f"""
        MATCH (old:{graph.document_label}) WHERE elementId(old) IN $ids
        OPTIONAL MATCH (chunk)-[:{part_of}]->(old)
        """
        copies = f"""
        MATCH (chunk:{CHUNK_COPY}) WHERE chunk.version IN $versions
        OPTIONAL MATCH (chunk)-[:{part_of}]->(old)
        """
        with_entities = f"""
        OPTIONAL MATCH (entity)-[:{from_chunk}]->(chunk)
        WITH collect(DISTINCT old) + collect(DISTINCT chunk) AS outdated,
             collect(DISTINCT entity) AS entities
        FOREACH (node IN outdated | DETACH DELETE node)
        WITH entities
        UNWIND entities AS entity
        WITH entity WHERE NOT EXISTS {{ (entity)-[:{from_chunk}]->() }}
        DETACH DELETE entity
        """
        # What the KnowledgeGraphImporter wrote
        facts = """
        MATCH {match} WHERE any(v IN x.{list} WHERE v IN $versions)
        SET x.{list} = [v IN x.{list} WHERE NOT v IN $versions]
        WITH x WHERE size(x.{list}) = 0
        DETACH DELETE x
        """
        for query in (
            relationships,
            documents + with_entities,
            copies + with_entities,
            facts.format(match="()-[x]->()", list=VERSIONS).replace("DETACH DELETE", "DELETE"),
            facts.format(match="(x)", list=VERSIONS),
        ):
            tx.run(query, ids=ids, versions=versions).consume()

    def _checksum(self, document: Document) -> str:
        vector, chunking = self.settings.vector, self.settings.chunking
        version = [
            self.settings.llm.embedding_model,
            vector.dimensions,
            vector.embedding_property,
            chunking.chunk_size,
            chunking.chunk_overlap,
            document.text,
        ]
        return sha256(json.dumps(version).encode()).hexdigest()

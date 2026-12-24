"""Versions of a document in the database, and the lock for writing to it.

Each ingest stores a document as a new version. When the model has answered, the new version
replaces the ones that started before it. If two ingests of the same file overlap, the one that
started last wins, and the other one reports an error.
"""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from hashlib import sha256
from typing import Any, List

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

# One thread, because the files of a batch share the connections and the event loop
_waiting = ThreadPoolExecutor(max_workers=1)


def relationship_key(source: Any, type_: str, target: Any) -> str:
    return f"{source} -{type_}-> {target}"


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
        # With the constraint, MERGE waits for the transaction that merges the same node
        constraint = f"""
        CREATE CONSTRAINT {LOCK} IF NOT EXISTS FOR (lock:{LOCK}) REQUIRE lock.id IS UNIQUE
        """
        with ExitStack() as held:
            session = held.enter_context(self.db.session())
            session.execute_write(lambda tx: tx.run(constraint).consume())
            transaction = session.begin_transaction()
            # The node is never stored
            held.callback(transaction.rollback)
            transaction.run(f"MERGE (:{LOCK} {{id: 1}})").consume()
            return held.pop_all()


class DocumentVersions:
    """Replaces the older versions of a document."""

    def __init__(self, db: Any, settings: Settings):
        self.db = db
        self.settings = settings

    def new_version(self) -> str:
        """Get an ID for an ingest that starts now. It is greater than the IDs before it."""
        query = "RETURN toString(datetime().epochMillis) + '-' + randomUUID() AS version"
        return self.db.execute_read(query)[0]["version"]

    def is_stored(self, document: Document) -> bool:
        """
        Check whether this text, and no other version of the document, is in the database.

        Other settings for the embeddings or the chunks make it another version.
        """
        query = f"""
        MATCH (d:{self.settings.graph.document_label} {{source: $source}})
        RETURN count(d) = 1 AND collect(properties(d).checksum) = [$checksum] AS stored
        """
        params = {"source": document.metadata.source, "checksum": self._checksum(document)}
        return self.db.execute_read(query, params)[0]["stored"]

    def replace_older(self, version: str, relationships: List[str]) -> None:
        """
        Remove the older versions with everything that only they mention.

        Args:
            version: Version of the document that was stored
            relationships: Keys of the relationships that will be stored for it
        """
        with self.db.session() as session:
            if not session.execute_write(self._replace_older, version, relationships):
                raise RuntimeError(
                    "The document was removed during the ingest, for example because a later"
                    " ingest of the same file has finished"
                )

    def finish(self, document: Document, version: str) -> None:
        """Mark a version as complete."""
        query = f"""
        MATCH (d:{self.settings.graph.document_label} {{version: $version}})
        SET d.checksum = $checksum
        """
        self.db.execute_write(query, {"version": version, "checksum": self._checksum(document)})

    def _replace_older(self, tx: Any, version: str, relationships: List[str]) -> bool:
        label = self.settings.graph.document_label
        # A newer version counts when it is complete, because its ingest can still fail
        found = tx.run(
            f"""
            MATCH (new:{label} {{version: $version}})
            SET new.{RELATIONSHIPS} = $relationships
            WITH new
            OPTIONAL MATCH (other:{label} {{source: new.source}}) WHERE other <> new
            WITH new, collect(other) AS others
            WITH new, [d IN others WHERE d.version IS NULL OR d.version < new.version] AS older,
                 any(d IN others WHERE d.version > new.version
                     AND properties(d).checksum IS NOT NULL) AS too_late
            WITH too_late, CASE WHEN too_late THEN [new] ELSE older END AS outdated
            RETURN too_late, [d IN outdated | elementId(d)] AS ids,
                   [d IN outdated WHERE d.version IS NOT NULL | d.version] AS versions
            """,
            version=version,
            relationships=relationships,
        ).single()
        if found and found["ids"]:
            self._delete(tx, version, found["ids"], found["versions"])
        return found is not None and not found["too_late"]

    def _delete(self, tx: Any, version: str, ids: List[str], versions: List[str]) -> None:
        graph = self.settings.graph
        part_of, from_chunk = graph.part_of_document_rel, graph.from_chunk_rel
        # Relationships between entities that both stay. A document without a list was stored
        # before there were lists. If it mentions both entities, it may be the source.
        # The new version does not count, because it is about to write its own.
        relationships = f"""
        MATCH (old:{graph.document_label}) WHERE elementId(old) IN $ids
        MATCH (old)<-[:{part_of}]-(chunk)<-[:{from_chunk}]-(a)-[r]->(b)-[:{from_chunk}]->(chunk)
        WITH old, a, r, b,
             toStringOrNull(a.name) + ' -' + type(r) + '-> ' + toStringOrNull(b.name) AS key
        WHERE key IN old.{RELATIONSHIPS} AND NOT EXISTS {{
            MATCH (a)-[:{from_chunk}]->(c)-[:{part_of}]->(other)
            WHERE NOT elementId(other) IN $ids AND coalesce(other.version, '') <> $version
              AND (key IN other.{RELATIONSHIPS}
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
            tx.run(query, version=version, ids=ids, versions=versions).consume()

    def _checksum(self, document: Document) -> str:
        chunking = self.settings.chunking
        version = [
            self.settings.llm.embedding_model,
            chunking.chunk_size,
            chunking.chunk_overlap,
            document.text,
        ]
        return sha256(json.dumps(version).encode()).hexdigest()

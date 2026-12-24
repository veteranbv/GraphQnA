"""Parts for the SimpleKGPipeline of neo4j-graphrag.

The pipeline finds entities, and it stores the chunks they come from. The chunks of
a document are already in the database, with their embeddings. These parts give the
pipeline the same chunks, and then move the links of the entities to the stored ones.
Otherwise every search finds each passage twice.
"""

from contextlib import suppress
from functools import wraps
from typing import Any, Callable, Dict, Iterator, List

try:
    from neo4j_graphrag.components.kg_writer import Neo4jWriter
    from neo4j_graphrag.components.text_splitters.base import TextSplitter
    from neo4j_graphrag.components.types import Neo4jGraph, TextChunk, TextChunks
except ImportError:  # Older versions
    from neo4j_graphrag.experimental.components.kg_writer import Neo4jWriter
    from neo4j_graphrag.experimental.components.text_splitters.base import TextSplitter
    from neo4j_graphrag.experimental.components.types import Neo4jGraph, TextChunk, TextChunks
from neo4j_graphrag.embeddings.base import Embedder

from graphqna.config.settings import GraphSettings
from graphqna.ingest.versions import CHUNK_COPY, DocumentVersions, WriteLock, relationship_key
from graphqna.models.document import DocumentChunk

# Labels of the nodes that exist only until the links are moved. The vector index does not see them,
# and the kg methods leave labels with two underscores out of their schema.
DOCUMENT_COPY = "__DocumentCopy__"



def lexical_graph_config(graph: GraphSettings) -> Dict[str, str]:
    return {
        "chunk_node_label": CHUNK_COPY,
        "document_node_label": DOCUMENT_COPY,
        "chunk_to_document_relationship_type": graph.part_of_document_rel,
        "next_chunk_relationship_type": graph.next_chunk_rel,
        "node_to_chunk_relationship_type": graph.from_chunk_rel,
    }


class StoredChunks(TextSplitter):
    """Gives the pipeline the chunks that are already stored."""

    def __init__(self, chunks: List[DocumentChunk], version: str):
        self.chunks = chunks
        self.version = version

    def iter_chunks(self, text: str) -> Iterator[TextChunk]:
        for chunk in self.chunks:
            yield TextChunk(
                text=chunk.text,
                index=chunk.index,
                metadata={
                    "stored_chunk": chunk.metadata["element_id"],
                    "version": self.version,
                },
            )

    async def run(self, text: str) -> TextChunks:
        return TextChunks(chunks=list(self.iter_chunks(text)))


class NoEmbeddings(Embedder):
    """The pipeline wants an embedding for each copy, and nobody reads it."""

    def embed_query(self, text: str) -> List[float]:
        return [1.0]


def _relationship_keys(graph: Neo4jGraph) -> List[str]:
    named = {
        node.id: (node.label, node.properties["name"])
        for node in graph.nodes
        if node.properties.get("name") is not None
    }
    return sorted(
        {
            relationship_key(*named[r.start_node_id], r.type, *named[r.end_node_id])
            for r in graph.relationships
            if r.start_node_id in named and r.end_node_id in named
        }
    )


class CheckedNeo4jWriter(Neo4jWriter):
    """Removes the copies, and replaces the older versions of the document.

    The older versions go when the new graph is stored, so a failure does not cost the old one.
    After this, neo4j-graphrag merges entities with the same name and keeps the properties of the
    older one. So the older versions must go before that.

    The caller releases the lock when the entities are merged.

    It raises an exception when Neo4j refuses the graph. The Neo4jWriter only returns a status,
    and the pipeline does not look at it.
    """

    def __init__(
        self,
        *args: Any,
        graph: GraphSettings,
        versions: DocumentVersions,
        version: str,
        lock: WriteLock,
        write_facts: Callable[[Any], None],
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)
        self.graph = graph
        self.versions = versions
        self.version = version
        self.lock = lock
        self.write_facts = write_facts

    @wraps(Neo4jWriter.run)  # The pipeline reads its inputs from the signature
    async def run(self, graph, *args, **kwargs):
        graph = Neo4jGraph.model_validate(graph)  # The pipeline gives a dict
        await self.lock.acquire()
        self.versions.start(self.version, _relationship_keys(graph))
        try:
            result = await super().run(graph, *args, **kwargs)
            if result.status != "SUCCESS":
                error = (result.metadata or {}).get("error")
                raise RuntimeError(f"Neo4j did not accept the graph: {error}")
        except Exception:
            with suppress(Exception):
                self._remove(graph)
            raise
        self._move_links()
        self.versions.replace_older(self.version, self.write_facts)
        return result

    def _remove(self, graph: Neo4jGraph) -> None:
        # Some of the nodes can be there without a link, so no later ingest would find them.
        # The ID contains a UUID. In older versions it is a normal property.
        query = """
        MATCH (n:__KGBuilder__) WHERE n.__tmp_internal_id IN $ids OR n.id IN $ids
        DETACH DELETE n
        """
        ids = [node.id for node in graph.nodes]
        self.driver.execute_query(query, ids=ids, database_=self.neo4j_database)

    def _move_links(self) -> None:
        query = f"""
        MATCH (copy:{CHUNK_COPY} {{version: $version}})
        MATCH (chunk) WHERE elementId(chunk) = copy.stored_chunk
        OPTIONAL MATCH (copy)-[:{self.graph.part_of_document_rel}]->(document:{DOCUMENT_COPY})
        WITH copy, chunk, document,
             [(entity)-[:{self.graph.from_chunk_rel}]->(copy) | entity] AS entities
        FOREACH (entity IN entities |
            MERGE (entity)-[:{self.graph.from_chunk_rel}]->(chunk))
        DETACH DELETE copy, document
        """
        self.driver.execute_query(query, version=self.version, database_=self.neo4j_database)

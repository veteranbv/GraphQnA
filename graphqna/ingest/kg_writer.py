"""Parts for the SimpleKGPipeline of neo4j-graphrag.

The pipeline finds entities, and it stores the chunks they come from. The chunks of
a document are already in the database, with their embeddings. These parts give the
pipeline the same chunks, and then move the links of the entities to the stored ones.
Otherwise every search finds each passage twice.
"""

import asyncio
from functools import wraps
from typing import Any, Callable, Dict, Iterator, List

from neo4j.exceptions import Neo4jError

try:
    from neo4j_graphrag.components.kg_writer import Neo4jWriter
    from neo4j_graphrag.components.text_splitters.base import TextSplitter
    from neo4j_graphrag.components.types import TextChunk, TextChunks
except ImportError:  # Older versions
    from neo4j_graphrag.experimental.components.kg_writer import Neo4jWriter
    from neo4j_graphrag.experimental.components.text_splitters.base import TextSplitter
    from neo4j_graphrag.experimental.components.types import TextChunk, TextChunks
from neo4j_graphrag.embeddings.base import Embedder

from graphqna.config.settings import GraphSettings
from graphqna.models.document import DocumentChunk

# Labels of the nodes that exist only until the links are moved. The vector index does not see them,
# and the kg methods leave labels with two underscores out of their schema.
CHUNK_COPY = "__ChunkCopy__"
DOCUMENT_COPY = "__DocumentCopy__"

ENTITY_NOT_FOUND = "Neo.ClientError.Statement.EntityNotFound"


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

    def __init__(self, chunks: List[DocumentChunk]):
        self.chunks = chunks

    def iter_chunks(self, text: str) -> Iterator[TextChunk]:
        for chunk in self.chunks:
            yield TextChunk(
                text=chunk.text,
                index=chunk.index,
                metadata={"stored_chunk": chunk.metadata["element_id"]},
            )

    async def run(self, text: str) -> TextChunks:
        return TextChunks(chunks=list(self.iter_chunks(text)))


class NoEmbeddings(Embedder):
    """The pipeline wants an embedding for each copy, and nobody reads it."""

    def embed_query(self, text: str) -> List[float]:
        return [1.0]


class CheckedNeo4jWriter(Neo4jWriter):
    """Raises an exception when Neo4j refuses the graph, and removes the copies.

    The Neo4jWriter only returns a status, and the pipeline does not look at it.
    """

    def __init__(
        self,
        *args: Any,
        graph: GraphSettings,
        chunks: List[DocumentChunk],
        before_write: Callable[[], None],
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)
        self.graph = graph
        self.chunks = chunks
        self.before_write = before_write

    @wraps(Neo4jWriter.run)  # The pipeline reads its inputs from the signature
    async def run(self, *args, **kwargs):
        self.before_write()
        result = await super().run(*args, **kwargs)
        if result.status != "SUCCESS":
            error = (result.metadata or {}).get("error")
            raise RuntimeError(f"Neo4j did not accept the graph: {error}")
        await self._move_links()
        return result

    async def _move_links(self) -> None:
        query = f"""
        MATCH (copy:{CHUNK_COPY}) WHERE copy.stored_chunk IN $stored_chunks
        MATCH (chunk) WHERE elementId(chunk) = copy.stored_chunk
        OPTIONAL MATCH (copy)-[:{self.graph.part_of_document_rel}]->(document:{DOCUMENT_COPY})
        WITH copy, chunk, document,
             [(entity)-[:{self.graph.from_chunk_rel}]->(copy) | entity] AS entities
        FOREACH (entity IN entities |
            MERGE (entity)-[:{self.graph.from_chunk_rel}]->(chunk))
        DETACH DELETE copy, document
        """
        stored_chunks = [chunk.metadata["element_id"] for chunk in self.chunks]
        for seconds in (0.1, 0.3, 1, 3, None):
            try:
                self.driver.execute_query(
                    query, stored_chunks=stored_chunks, database_=self.neo4j_database
                )
                return
            except Neo4jError as error:
                # Another ingest merged one of the entities at the same moment. Nothing was changed.
                if error.code != ENTITY_NOT_FOUND or seconds is None:
                    raise
                await asyncio.sleep(seconds)

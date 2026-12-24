"""Graph writer for the SimpleKGPipeline of neo4j-graphrag."""

from functools import wraps

try:
    from neo4j_graphrag.components.kg_writer import Neo4jWriter
except ImportError:  # Older versions
    from neo4j_graphrag.experimental.components.kg_writer import Neo4jWriter


class CheckedNeo4jWriter(Neo4jWriter):
    """Raises an exception when Neo4j refuses the graph.

    The Neo4jWriter only returns a status, and the pipeline does not look at it.
    """

    @wraps(Neo4jWriter.run)  # The pipeline reads its inputs from the signature
    async def run(self, *args, **kwargs):
        result = await super().run(*args, **kwargs)
        if result.status != "SUCCESS":
            error = (result.metadata or {}).get("error")
            raise RuntimeError(f"Neo4j did not accept the graph: {error}")
        return result

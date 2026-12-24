"""Knowledge graph retrieval for direct graph queries."""

import logging
import time
from typing import Any, Dict, List, Optional, Union

from neo4j_graphrag.generation import GraphRAG, RagTemplate
from neo4j_graphrag.llm import OpenAILLM
from neo4j_graphrag.retrievers import Text2CypherRetriever
from neo4j_graphrag.types import RetrieverResultItem

from graphqna.config import Settings, get_settings
from graphqna.cypher import CheckedDriver
from graphqna.db import Neo4jDatabase
from graphqna.messages import fill_response_messages
from graphqna.models.entity import Entity, Relationship
from graphqna.models.response import KnowledgeGraphQueryResult, QueryResponse
from graphqna.retrieval.base import BaseRetriever
from graphqna.sources import plain

logger = logging.getLogger(__name__)


class KnowledgeGraphRetriever(BaseRetriever):
    """
    Knowledge graph retriever for direct Cypher queries.
    
    This retriever uses the LLM to generate Cypher queries to directly
    query the knowledge graph for answers.
    """

    def __init__(
        self,
        db: Optional[Neo4jDatabase] = None,
        settings: Optional[Settings] = None,
        **kwargs
    ):
        """
        Initialize the knowledge graph retriever.
        
        Args:
            db: Neo4j database connection (optional)
            settings: Application settings (optional)
            **kwargs: Additional keyword arguments passed to the parent class
        """
        super().__init__(db=db, settings=settings, **kwargs)
        
        # Create the LLM for answering questions
        self.llm = OpenAILLM(
            model_name=self.settings.llm.model,
            api_key=self.settings.llm.api_key,
            model_params={
                "temperature": self.settings.llm.temperature,
            }
        )
        
        # Generate schema description
        neo4j_schema = self._get_kg_schema()
        
        # Initialize the Text2Cypher retriever
        self.kg_retriever = Text2CypherRetriever(
            driver=self.db.get_driver(),
            llm=self.llm,
            neo4j_schema=neo4j_schema,
            result_formatter=self._format_record,
            neo4j_database=self.settings.neo4j.database,
        )
        self.kg_retriever.driver = CheckedDriver(self.kg_retriever.driver)
        
        # Create the prompt template for kg retrieval
        self.prompt_template = RagTemplate(
            template=fill_response_messages(
                """
            Answer the following question based on the information retrieved directly from the knowledge graph:
            
            Question: {query_text}
            
            Context: {context}
            
            Guidelines:
            1. Use ONLY information that is EXPLICITLY returned from the knowledge graph query.
            2. Do not augment the knowledge graph results with general knowledge.
            3. If the knowledge graph contains incomplete information, provide only what can be directly verified.
            4. If no relevant information is returned, respond with "{not_applicable}"
            5. Be precise about entities and relationships in your answer, citing the specific data returned.
            6. End with: "{verify_info}"
            """,
                self.settings.domain_name,
                self.settings.response_templates,
            ),
            expected_inputs=["context", "query_text"]
        )
        
    @staticmethod
    def _format_record(record: Any) -> RetrieverResultItem:
        """Give the model the whole record, and keep its values for the sources."""
        return RetrieverResultItem(content=str(record), metadata=plain(record.data()))

    def _get_kg_schema(self) -> str:
        """
        Generate a schema description for the knowledge graph based on database inspection.
        
        Returns:
            str: Schema for the Text2Cypher retriever
        """
        try:
            # Labels that start with two underscores are internal ones of neo4j-graphrag
            nodes_query = """
            CALL db.schema.nodeTypeProperties()
            YIELD nodeLabels, propertyName, propertyTypes
            UNWIND nodeLabels AS label
            WITH DISTINCT label, propertyName AS name, propertyTypes[0] AS type
            WHERE NOT label STARTS WITH '__' AND NOT name STARTS WITH '__'
              AND NOT name IN ['embedding', 'text']
            RETURN label, name, type
            ORDER BY label, name
            """
            relationships_query = """
            MATCH (a)-[r]->(b)
            WITH DISTINCT labels(a) AS sources, type(r) AS type, labels(b) AS targets
            UNWIND sources AS source
            UNWIND targets AS target
            WITH DISTINCT source, type, target
            WHERE NOT source STARTS WITH '__' AND NOT target STARTS WITH '__'
            RETURN source, type, target
            ORDER BY source, type, target
            """
            with self.db.session() as session:
                properties = session.run(nodes_query).data()
                relationships = session.run(relationships_query).data()

            nodes: Dict[str, Dict[str, str]] = {}
            for row in properties:
                type_name = row["type"].upper()
                type_name = {"LONG": "INTEGER", "DOUBLE": "FLOAT"}.get(type_name, type_name)
                nodes.setdefault(row["label"], {}).setdefault(row["name"], type_name)

            schema = "Node properties:\n"
            for label, types in nodes.items():
                listed = ", ".join(f"{name}: {type_name}" for name, type_name in types.items())
                schema += f"{label} {{{listed}}}\n"

            schema += "\nThe relationships:\n"
            for row in relationships:
                schema += f"(:{row['source']})-[:{row['type']}]->(:{row['target']})\n"

            return schema
            
        except Exception as e:
            logger.warning(f"Error generating schema: {str(e)}")
            # Use the fallback schema from domain config
            domain_config = self.settings.domain_prompts
            if hasattr(self.settings, 'fallback_schema'):
                return self.settings.fallback_schema
            
            # For backward compatibility
            return domain_config.get("fallback_schema", """
            Node properties:
            Feature {name: STRING, description: STRING, category: STRING}
            Process {name: STRING, description: STRING}
            Task {name: STRING, description: STRING}
            Role {name: STRING, description: STRING}
            Chunk {text: STRING, index: INTEGER}
            
            The relationships:
            (:Process)-[:HAS_STEP]->(:Task)
            (:Feature)-[:REQUIRES]->(:Feature)
            (:Task)-[:PERFORMED_BY]->(:Role)
            (:Feature)-[:PART_OF]->(:Feature)
            (:Chunk)-[:NEXT_CHUNK]->(:Chunk)
            """)

    def retrieve(
        self, 
        query: str, 
        top_k: Optional[int] = None, 
        **kwargs
    ) -> List[Dict[str, Any]]:
        """
        Retrieve relevant context by directly querying the knowledge graph.
        
        Args:
            query: The query text
            top_k: Number of results to retrieve (not used for kg retrieval)
            **kwargs: Additional keyword arguments
            
        Returns:
            List of retrieved context items
        """
        try:
            # Execute the Text2Cypher retrieval
            retriever_result = self.kg_retriever.search(query_text=query)
            
            # The result contains the generated Cypher query and its results
            cypher_query = retriever_result.metadata.get("cypher", "")
            query_results = [item.metadata for item in retriever_result.items]
            
            # Format results as a single dictionary
            result = {
                "cypher_query": cypher_query,
                "results": query_results,
            }
            
            return [result]
        except Exception as e:
            logger.error(f"Error in knowledge graph retrieval: {str(e)}")
            # Return empty results on error
            return []
            
    def answer_question(
        self, 
        query: str, 
        top_k: Optional[int] = None, 
        **kwargs
    ) -> QueryResponse:
        """
        Answer a question using knowledge graph retrieval.
        
        Args:
            query: The question to answer
            top_k: Number of results to retrieve (not used for kg retrieval)
            **kwargs: Additional keyword arguments
            
        Returns:
            Query response with answer and context
        """
        start_time = time.time()
        
        try:
            # Create GraphRAG pipeline for knowledge graph retrieval
            rag = GraphRAG(
                retriever=self.kg_retriever, 
                llm=self.llm,
                prompt_template=self.prompt_template
            )

            # Run the RAG pipeline
            rag_result = rag.search(query_text=query, return_context=True)
            
            # Calculate response time
            response_time = time.time() - start_time
            
            # Parse entity and relationship data from retrieval context
            entities = []
            relationships = []
            raw_results = []
            
            # Extract raw results and generated Cypher query
            cypher_query = ""
            if rag_result.retriever_result:
                cypher_query = rag_result.retriever_result.metadata.get("cypher", "")
                for result in rag_result.retriever_result.items:
                    item = result.metadata
                    if isinstance(item, dict):
                        # Add to raw results
                        raw_results.append(item)
                        
                        # Extract node data
                        for key, value in item.items():
                            # Try to determine if this is an entity by checking for labels
                            if isinstance(value, dict) and "labels" in value:
                                try:
                                    entity = Entity(
                                        labels=value.get("labels", []),
                                        properties=value.get("properties", {}),
                                        node_id=value.get("id")
                                    )
                                    entities.append(entity)
                                except Exception:
                                    pass
            
            # Create KG query result
            kg_result = KnowledgeGraphQueryResult(
                query=cypher_query,
                entities=entities,
                relationships=relationships,
                raw_results=raw_results
            )
            
            # Create response
            return QueryResponse(
                query=query,
                answer=rag_result.answer,
                retrieval_method="kg",
                query_time=response_time,
                context=kg_result,
            )
        except Exception as e:
            logger.error(f"Error answering question with knowledge graph retrieval: {str(e)}")
            import traceback
            logger.error(traceback.format_exc())
            
            # Calculate response time even for errors
            response_time = time.time() - start_time
            
            # Return error response
            return QueryResponse(
                query=query,
                answer=f"Error retrieving answer: {str(e)}",
                retrieval_method="kg",
                query_time=response_time,
                context=None,
                metadata={"error": str(e)},
            )
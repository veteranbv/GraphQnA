"""Knowledge graph importer for Neo4j."""

import logging
from typing import Dict, List, Optional, Any, Tuple

from neo4j import Result

from graphqna.config import Settings, get_settings
from graphqna.db import Neo4jDatabase
from graphqna.ingest.kg_builder import KnowledgeGraph, Node, Relationship, Property
from graphqna.labels import neo4j_label, neo4j_rel_type

logger = logging.getLogger(__name__)

# The documents that a node or relationship comes from. The kg method leaves properties
# with two underscores out of its schema.
DOCUMENTS = "__documents"
UNKNOWN = "unknown"


def _add_document(variable: str) -> str:
    # What is there without a list has an unknown origin, and forget_documents must not delete it
    known = f"coalesce({variable}.{DOCUMENTS}, ['{UNKNOWN}'])"
    return f"SET {variable}.{DOCUMENTS} = [id IN {known} WHERE id <> $document_id] + $document_id"


class KnowledgeGraphImporter:
    """
    Import knowledge graphs into Neo4j.
    
    This class handles importing nodes and relationships from a knowledge graph
    into a Neo4j database.
    """
    
    def __init__(
        self,
        db: Optional[Neo4jDatabase] = None,
        settings: Optional[Settings] = None,
    ):
        """
        Initialize the knowledge graph importer.
        
        Args:
            db: Neo4j database connection
            settings: Application settings
        """
        self.db = db or Neo4jDatabase()
        self.settings = settings or get_settings()
        
    def import_knowledge_graph(
        self,
        kg: KnowledgeGraph,
        source_id: Optional[str] = None,
        document_id: Optional[str] = None,
    ) -> Tuple[int, int]:
        """
        Import a knowledge graph into Neo4j.
        
        Args:
            kg: The knowledge graph to import
            source_id: Optional source identifier (e.g., document ID)
            document_id: Element ID of the document node, for forget_documents
            
        Returns:
            Tuple of (nodes_imported, relationships_imported)
        """
        nodes_imported = 0
        rels_imported = 0
        
        try:
            # Import nodes first
            for node in kg.nodes:
                if self._import_node(node, source_id, document_id):
                    nodes_imported += 1
                
            # Then import relationships
            for rel in kg.relationships:
                if self._import_relationship(rel, source_id, document_id):
                    rels_imported += 1
                    
            logger.info(f"Imported {nodes_imported} nodes and {rels_imported} relationships")
            return (nodes_imported, rels_imported)
        except Exception as e:
            logger.error(f"Error importing knowledge graph: {str(e)}")
            return (nodes_imported, rels_imported)
    
    def forget_documents(self, document_ids: List[str]) -> None:
        """
        Delete the nodes and relationships that come only from these documents.
        
        Args:
            document_ids: Element IDs of the document nodes
        """
        for match, delete in (("()-[x]->()", "DELETE"), ("(x)", "DETACH DELETE")):
            query = f"""
            MATCH {match} WHERE any(id IN x.{DOCUMENTS} WHERE id IN $document_ids)
            SET x.{DOCUMENTS} = [id IN x.{DOCUMENTS} WHERE NOT id IN $document_ids]
            WITH x WHERE size(x.{DOCUMENTS}) = 0
            {delete} x
            """
            self.db.execute_write(query, {"document_ids": document_ids})

    def _import_node(
        self, node: Node, source_id: Optional[str] = None, document_id: Optional[str] = None
    ) -> bool:
        """
        Import a node into Neo4j.
        
        Args:
            node: The node to import
            source_id: Optional source identifier
            
        Returns:
            bool: True if successful, False otherwise
        """
        properties = self._node_properties_to_dict(node, source_id)

        try:
            node_type = neo4j_label(node.type)
            query = f"""
            MERGE (n:{node_type} {{id: $id}})
            ON CREATE SET n += $properties, n.{DOCUMENTS} = []
            ON MATCH SET n += $properties
            {_add_document("n")}
            RETURN n
            """
            with self.db.session() as session:
                result = session.run(
                    query,
                    id=node.id,
                    properties=properties,
                    document_id=document_id or UNKNOWN,
                )
                # Check if node was created
                summary = result.consume()
                return summary.counters.nodes_created > 0 or summary.counters.properties_set > 0
        except Exception as e:
            logger.error(f"Error importing node {node.id}: {str(e)}")
            return False

    def _import_relationship(
        self, rel: Relationship, source_id: Optional[str] = None, document_id: Optional[str] = None
    ) -> bool:
        """
        Import a relationship into Neo4j.
        
        Args:
            rel: The relationship to import
            source_id: Optional source identifier
            
        Returns:
            bool: True if successful, False otherwise
        """
        properties = self._rel_properties_to_dict(rel, source_id)

        try:
            source_type = neo4j_label(rel.source.type)
            target_type = neo4j_label(rel.target.type)
            rel_type = neo4j_rel_type(rel.type)
            # The model can link a node that is missing in its list of nodes
            query = f"""
            MERGE (source:{source_type} {{id: $source_id}})
            ON CREATE SET source += $source_properties, source.{DOCUMENTS} = []
            MERGE (target:{target_type} {{id: $target_id}})
            ON CREATE SET target += $target_properties, target.{DOCUMENTS} = []
            MERGE (source)-[r:{rel_type}]->(target)
            ON CREATE SET r += $properties, r.{DOCUMENTS} = []
            ON MATCH SET r += $properties
            {_add_document("source")}
            {_add_document("target")}
            {_add_document("r")}
            RETURN r
            """
            with self.db.session() as session:
                result = session.run(
                    query,
                    source_id=rel.source.id,
                    target_id=rel.target.id,
                    source_properties=self._node_properties_to_dict(rel.source, source_id),
                    target_properties=self._node_properties_to_dict(rel.target, source_id),
                    properties=properties,
                    document_id=document_id or UNKNOWN,
                )
                # Check if relationship was created
                summary = result.consume()
                return summary.counters.relationships_created > 0 or summary.counters.properties_set > 0
        except Exception as e:
            logger.error(f"Error importing relationship from {rel.source.id} to {rel.target.id}: {str(e)}")
            return False

    def _node_properties_to_dict(self, node: Node, source_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Convert node properties to a dictionary.
        
        Args:
            node: The node with properties
            source_id: Optional source identifier
            
        Returns:
            Dict: Node properties as a dictionary
        """
        properties = {"name": node.id}  # Use ID as name by default
        
        # Add custom properties
        if node.properties:
            for prop in node.properties:
                key = self._format_property_key(prop.key)
                properties[key] = prop.value
                
                # If there's a name property, update the name
                if key.lower() == "name":
                    properties["name"] = prop.value
        
        # Last, because the model can also return properties with these names
        properties.pop(DOCUMENTS, None)
        properties["id"] = node.id
        if source_id:
            properties["sourceId"] = source_id
                    
        return properties
    
    def _rel_properties_to_dict(self, rel: Relationship, source_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Convert relationship properties to a dictionary.
        
        Args:
            rel: The relationship with properties
            source_id: Optional source identifier
            
        Returns:
            Dict: Relationship properties as a dictionary
        """
        properties = {}
        
        # Add custom properties
        if rel.properties:
            for prop in rel.properties:
                key = self._format_property_key(prop.key)
                properties[key] = prop.value
        
        # Last, because the model can also return properties with these names
        properties.pop(DOCUMENTS, None)
        if source_id:
            properties["sourceId"] = source_id
                    
        return properties
    
    def _format_property_key(self, key: str) -> str:
        """
        Format property key to camelCase.
        
        Args:
            key: Property key to format
            
        Returns:
            str: Formatted property key
        """
        words = key.split()
        if not words:
            return key
            
        first_word = words[0].lower()
        capitalized_words = [word.capitalize() for word in words[1:]]
        return "".join([first_word] + capitalized_words)
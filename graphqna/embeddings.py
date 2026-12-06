from typing import List


class EmbeddingDimensionError(ValueError):
    pass


def require_dimensions(vector: List[float], expected: int) -> List[float]:
    current = len(vector)
    if current != expected:
        raise EmbeddingDimensionError(
            f"Embedding length is {current}, EMBEDDING_DIMENSIONS is {expected}. "
            "Set EMBEDDING_DIMENSIONS to the length the embedding model returns "
            "(3072 for text-embedding-3-large) and rebuild the vector index. "
            "Do not truncate or pad the vector."
        )
    return vector

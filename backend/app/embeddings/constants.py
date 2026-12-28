"""The function-embedding vectors shared by the embedder, schema and search.

The embedding model fixes the vector length, the Neo4j vector index is created
for that length, and semantic search queries that index by name. All three read
these values so a model change cannot leave the index or search behind.
"""

EMBEDDING_MODEL = "text-embedding-3-small"
EMBEDDING_DIMENSIONS = 1536
# Neo4j keeps an existing index when asked to create one under the same name, so
# a change to the indexed properties, dimensions or similarity needs a new name.
FUNCTION_EMBEDDING_INDEX = "function_embeddings_by_repo"

# Local embeddings have their own property and index, so the vectors of two models
# are never compared. Each function also stores the version that embedded it.
LOCAL_EMBEDDING_DIMENSIONS = 1024
LOCAL_FUNCTION_EMBEDDING_INDEX = "function_local_embeddings_by_repo_version"

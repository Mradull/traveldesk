"""
rag/vector_store.py - the ChromaDB index of the policy chunks (owner: Piyush, M2).

PostgreSQL (policy_chunks) stays the source of truth: chunk text, ids, hashes and vectors.
ChromaDB is the search index built from it:
  * one collection, "policy_chunks", stored on disk in CHROMA_PATH (default backend/data/chroma);
  * one Chroma item per row: id = str(chunk_id), the same vector, the chunk text, and
    ref_id / section_title / source_file as metadata;
  * cosine distance, so similarity = 1 - distance (the same number the numpy version gave).
We pass our own all-MiniLM-L6-v2 vectors, so Chroma's built-in embedding model is never used.
Written only by scripts/ingest_policy.py (sync_from_rows); read by rag/retriever.py (open_collection).
"""
from pathlib import Path

import chromadb
from chromadb.api.client import SharedSystemClient
from chromadb.api.models.Collection import Collection
from chromadb.config import Settings as ChromaSettings

from app.core.config import get_settings

COLLECTION = "policy_chunks"


def _client() -> chromadb.ClientAPI:
    """A fresh client on CHROMA_PATH (relative paths are relative to backend/)."""
    path = Path(get_settings().chroma_path)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[2] / path
    # Chroma keeps one shared client per folder, with the index loaded in memory. Clearing it
    # makes this process re-read the folder, so it sees what another process (ingestion) wrote.
    SharedSystemClient.clear_system_cache()
    return chromadb.PersistentClient(path=str(path), settings=ChromaSettings(anonymized_telemetry=False))


def open_collection() -> Collection:
    """The existing collection; raises if ingestion has never been run (no silent empty index)."""
    return _client().get_collection(COLLECTION, embedding_function=None)


def sync_from_rows(rows: list) -> None:
    """Make the Chroma collection hold exactly these policy_chunks rows: upsert every row,
    then delete items whose chunk no longer exists. Safe to run any number of times."""
    collection = _client().get_or_create_collection(
        COLLECTION, embedding_function=None, configuration={"hnsw": {"space": "cosine"}})
    ids = [str(r["chunk_id"]) for r in rows]
    if rows:
        collection.upsert(
            ids=ids,
            embeddings=[list(r["embedding"]) for r in rows],
            documents=[r["content"] for r in rows],
            metadatas=[{"ref_id": r["ref_id"], "section_title": r["section_title"],
                        "source_file": r["source_file"]} for r in rows])
    stale = set(collection.get(include=[])["ids"]) - set(ids)
    if stale:
        collection.delete(ids=list(stale))

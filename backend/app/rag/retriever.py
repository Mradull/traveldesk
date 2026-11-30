"""
rag/retriever.py - find the policy chunks closest to a question (owner: Piyush, M2).

How it works:
  1. The chunk vectors live in a ChromaDB collection (rag/vector_store.py), built from
     policy_chunks by scripts/ingest_policy.py. The collection is opened once and reopened only
     when the table's fingerprint (count, max id) changes, i.e. after ingestion was run again.
  2. The question is embedded with the same model and Chroma returns the nearest chunks by
     cosine distance; similarity = 1 - distance.
  3. The top RAG_TOP_K chunks are returned, keeping only those >= RAG_MIN_SIMILARITY.
Any embedding, ChromaDB or database failure raises RetrievalError; the caller turns it into
POLICY_RETRIEVAL_FAILED (Vera then says policy information is temporarily unavailable).
"""
import threading

from app.core.config import get_settings
from app.core.database import transaction
from app.rag import embeddings, vector_store
from app.repositories import policy_chunk_repo
from app.schemas import RetrievedChunk


class RetrievalError(Exception):
    """Embedding model, ChromaDB or database unavailable."""


_lock = threading.Lock()
_cache: dict = {"fingerprint": None, "collection": None}


def _collection():
    """Return the Chroma collection, reopening it only if ingestion changed policy_chunks."""
    with transaction() as conn:
        fp = policy_chunk_repo.fingerprint(conn)
    if fp == _cache["fingerprint"]:
        return _cache["collection"]
    if fp[0] == 0:
        raise RetrievalError("policy_chunks is empty - run scripts/ingest_policy.py")
    with _lock:   # several requests may arrive at once; reopen the index once
        _cache["collection"] = vector_store.open_collection()
        _cache["fingerprint"] = fp
    return _cache["collection"]


def _nearest(query: str, n: int) -> list[RetrievedChunk]:
    """The n chunks closest to the query, best first, with their cosine similarity."""
    try:
        collection = _collection()
        result = collection.query(query_embeddings=[embeddings.embed_query(query)], n_results=n,
                                  include=["documents", "metadatas", "distances"])
    except RetrievalError:
        raise
    except Exception as exc:   # embedding model, ChromaDB or database failure
        raise RetrievalError(f"{type(exc).__name__}: {exc}") from exc
    # Chroma answers per query embedding; we sent one, so take element [0] of each list.
    return [RetrievedChunk(chunk_id=int(cid), ref_id=meta["ref_id"], section_title=meta["section_title"],
                           content=doc, similarity=round(1.0 - float(dist), 4))
            for cid, doc, meta, dist in zip(result["ids"][0], result["documents"][0],
                                            result["metadatas"][0], result["distances"][0])]


def top_chunks(query: str, top_k: int | None = None) -> list[RetrievedChunk]:
    """The top_k closest chunks, best first, WITHOUT the similarity floor (logged as retrieved)."""
    return _nearest(query, top_k or get_settings().rag_top_k)


def search(query: str) -> list[RetrievedChunk]:
    """Top chunks that reach RAG_MIN_SIMILARITY - the only ones Vera may answer from."""
    return [c for c in top_chunks(query) if c.similarity >= get_settings().rag_min_similarity]


def best_similarity(query: str) -> float:
    """Highest similarity to any chunk; used by the intent router (>= 0.35 means POLICY)."""
    nearest = _nearest(query, 1)
    return nearest[0].similarity if nearest else 0.0

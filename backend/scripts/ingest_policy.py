"""
scripts/ingest_policy.py - build Vera's policy index (owner: Piyush, M2).

Run from backend/ after init_db.py, and again whenever one of the policy PDFs changes:
    python scripts/ingest_policy.py

Documents (POLICY_DOCUMENT_PATHS): data/expense_policy.pdf ([POL-x.y] rules) and
data/traveldesk_guide_faq.pdf ([GUIDE-n] steps and [FAQ-n] answers).

Steps: read each PDF's text -> chunk_policy() -> embed every chunk with all-MiniLM-L6-v2 ->
delete chunks whose text no longer exists -> insert chunks whose content_hash is new ->
rebuild the ChromaDB collection from policy_chunks.
Safe to run any number of times (idempotent). The running API notices the change on its
next search (the retriever compares the table fingerprint and reopens the Chroma index).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # so "import app" works from backend/

from pypdf import PdfReader                              # noqa: E402

from app.core.config import get_settings                 # noqa: E402
from app.core.database import transaction                # noqa: E402
from app.rag import vector_store                         # noqa: E402
from app.rag.chunker import chunk_policy                 # noqa: E402
from app.rag.embeddings import embed_texts               # noqa: E402
from app.repositories import policy_chunk_repo           # noqa: E402


def read_pdf_text(path: Path) -> str:
    """All text of a PDF, page after page. pypdf ends every page with a newline; it is
    stripped before joining so a page break never adds a blank line inside a rule."""
    return "\n".join(page.extract_text().rstrip("\n") for page in PdfReader(path).pages)


def main() -> None:
    settings = get_settings()
    backend_dir = Path(__file__).resolve().parents[1]
    documents = []                                 # (file name, its chunks), one entry per PDF
    for name in settings.policy_document_paths:
        path = Path(name)
        if not path.is_absolute():                 # relative paths are relative to backend/
            path = backend_dir / path
        chunks = chunk_policy(read_pdf_text(path))
        print(f"Read {path}: {len(chunks)} chunks from {len({c.ref_id for c in chunks})} rule ids")
        documents.append((path.name, chunks))

    items = [(name, c) for name, chunks in documents for c in chunks]   # (file name, chunk) pairs
    vectors = embed_texts([c.content for _, c in items])    # first run downloads the model (~90 MB)
    if len(vectors[0]) != settings.embedding_dimensions:
        raise SystemExit(f"Model returned {len(vectors[0])} dims, expected {settings.embedding_dimensions}")

    # One transaction: the index is never half-updated. Deletes run before inserts, so a rule
    # that moves from one PDF to the other (same text, same hash) is re-inserted under its new file.
    with transaction() as conn:
        removed = policy_chunk_repo.delete_other_files(conn, [name for name, _ in documents])
        for name, chunks in documents:
            removed += policy_chunk_repo.delete_stale(conn, name, [c.content_hash for c in chunks])
        added = sum(policy_chunk_repo.insert_if_new(
            conn, ref_id=c.ref_id, section_title=c.section_title, chunk_index=c.chunk_index,
            content=c.content, embedding=v, source_file=name, content_hash=c.content_hash)
            for (name, c), v in zip(items, vectors))
        # Rebuild Chroma before the commit: when the API sees the new fingerprint, Chroma is ready.
        vector_store.sync_from_rows(policy_chunk_repo.list_all(conn))
        total, _ = policy_chunk_repo.fingerprint(conn)
    print(f"policy_chunks: {added} added, {removed} removed, {total} in total (ChromaDB index rebuilt)")


if __name__ == "__main__":
    main()

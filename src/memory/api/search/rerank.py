"""
Cross-encoder reranking using VoyageAI's reranker.

Reranking improves search precision by using a cross-encoder model that
sees query and document together, rather than comparing embeddings separately.
"""

import logging
from collections.abc import Sequence

import voyageai

from memory.common import embedding, settings
from memory.api.search.embeddings import run_search_io
from memory.api.search.types import chunk_score
from memory.common.db.models import Chunk

logger = logging.getLogger(__name__)

DEFAULT_RERANK_MODEL = "rerank-2.5"

# Chat messages' titles are the whole message.
MAX_RERANK_TITLE_LENGTH = 200


def rerank_timeout(n_docs: int) -> float:
    """RERANK_TIMEOUT covers up to 100 candidates; larger requests take
    proportionally longer, so a big ``limit`` doesn't always fall back."""
    return settings.RERANK_TIMEOUT * max(1.0, n_docs / 100)


def merge_no_content_chunks(
    reranked: list[Chunk],
    no_content_chunks: Sequence[Chunk],
) -> list[Chunk]:
    """Merge content-less chunks into a reranked list and sort.

    Content-less chunks (e.g. rasterized PDF pages / images) can't be scored
    by the text cross-encoder. Don't strand them on the RRF scale — that's an
    order of magnitude below cross-encoder scores and would force every image
    chunk below every text chunk (and under any downstream min_score cut),
    regardless of how well it actually matched. Fall back to their raw
    embedding similarity, which is on a comparable 0..1 scale, so they compete
    fairly with reranked text. The merged list is sorted by boosted score
    (``chunk_score``) so the fallback-scored chunks interleave instead of always
    trailing.
    """
    merged = list(reranked)
    for chunk in no_content_chunks:
        fallback = getattr(chunk, "embedding_score", 0.0) or 0.0
        if fallback:
            chunk.relevance_score = fallback
        merged.append(chunk)

    merged.sort(key=chunk_score, reverse=True)
    return merged


async def rerank_chunks(
    query: str,
    chunks: Sequence[Chunk],
    model: str = DEFAULT_RERANK_MODEL,
) -> list[Chunk]:
    """
    Rerank chunks using VoyageAI's cross-encoder reranker.

    Cross-encoders are more accurate than bi-encoders (embeddings) because
    they see query and document together, allowing for deeper semantic matching.

    Args:
        query: The search query
        chunks: List of candidate chunks to rerank
        model: VoyageAI reranker model to use

    Returns:
        Chunks sorted by boosted reranker score
    """
    if not chunks:
        return []

    if not query.strip():
        return list(chunks)

    # Extract text content from chunks
    documents = []
    chunk_map = {}  # Map document index to chunk
    no_content_chunks = []  # Chunks without content (can't be reranked)

    for chunk in chunks:
        content = chunk.content or ""
        if not content and hasattr(chunk, "data"):
            try:
                data = chunk.data
                content = "\n".join(str(d) for d in data if isinstance(d, str))
            except Exception:
                pass

        if content:
            # Chunks rarely repeat their item's title, which is often what the query names.
            if title := (chunk.source_title or "")[:MAX_RERANK_TITLE_LENGTH]:
                content = f"{title}\n\n{content}"
            documents.append(content[:8000])  # VoyageAI has length limits
            chunk_map[len(documents) - 1] = chunk
        else:
            # Track chunks with no content - they'll be appended at the end
            no_content_chunks.append(chunk)

    if not documents:
        # Every candidate is content-less (pure image / PDF-page result set —
        # the exact case this fallback targets). Still apply the embedding-score
        # fallback rather than returning RRF-scale scores.
        return merge_no_content_chunks([], no_content_chunks)

    try:
        vo = voyageai.Client(  # pyright: ignore[reportPrivateImportUsage]
            api_key=embedding.voyage_api_key(), timeout=rerank_timeout(len(documents))
        )
        result = await run_search_io(
            vo.rerank,
            query=query,
            documents=documents,
            model=model,
        )

        # Map results back to chunks with updated scores
        reranked = []
        for item in result.results:
            chunk = chunk_map.get(item.index)
            if chunk:
                chunk.relevance_score = item.relevance_score
                reranked.append(chunk)

        return merge_no_content_chunks(reranked, no_content_chunks)

    except Exception as e:
        logger.warning(f"Reranking failed, returning original order: {e!r}")
        return list(chunks)
